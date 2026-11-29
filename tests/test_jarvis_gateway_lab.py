"""Synthetic server authority + actual DG02 consumer, no real IAM or provider."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import json
import shutil
import subprocess
import pytest
from test_jarvis_journey_lab import JourneyFixture
from test_jarvis_mission_bridge_lab import B, C, T
from orkio_v2.runtime.contracts import RuntimeChannel
from orkio_v2.runtime.mission_lab import Mission, Task, Approval, delegate
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_mission_proposal import ProposalRejected
from orkio_v2.services.jarvis_mission_bridge_lab import prepare_lab_mission

REQUEST = object()
FOREIGN = object()
FRONTEND = Path(__file__).resolve().parents[2] / 'frontend'

class Sessions:
    def __init__(self):
        self.binding = B
        self.foreign = replace(B, user_id='foreign-fixture')
    def authenticated_binding(self, request):
        if request is REQUEST:
            return self.binding
        if request is FOREIGN:
            return self.foreign
        return None


def setup(capacity=128):
    sessions, authority = Sessions(), JourneyFixture()
    gateway = JarvisGatewayLab(sessions=sessions, authority=authority, capacity=capacity)
    return sessions, authority, gateway


def start(g):
    return g.start(request=REQUEST, turn_id=T.turn_id)


def confirm(g, jid):
    return g.confirm(request=REQUEST, journey_id=jid)


def test_actual_dg02_candidate_only():
    _, a, g = setup()
    p = start(g); jid = p['journey_id']
    assert p['phase']=='proposal_only'
    assert g.confirmed_candidate(request=REQUEST, journey_id=jid) is None
    assert confirm(g,jid)==p
    a.confirmed=True
    q=confirm(g,jid)
    assert q['phase']=='execution_pending' and q['mission_id'] is None and not q['execution_allowed']
    c=g.confirmed_candidate(request=REQUEST,journey_id=jid)
    assert isinstance(c.mission,Mission) and c.mission.correlation_id==C.request_id
    assert c.mission.tenant_id==B.tenant_id and c.mission.mission_id==p['candidate_id']
    assert not c.blocked_context.internal_persistence_allowed and not c.blocked_context.external_write_allowed
    ts=(Task('t1','a1','lab'),Task('t2','a2','lab')); called=[]
    with pytest.raises(PermissionError):
        delegate(c.blocked_context,c.mission,ts,tuple(Approval(c.mission,t,'fixture') for t in ts),{(t.agent_id,t.capability):lambda:called.append(1) for t in ts})
    assert not called
    assert T.transcript not in json.dumps(q) and B.user_id not in json.dumps(q)

@pytest.mark.parametrize('action',['confirm','observe','cancel','disconnect','confirmed_candidate'])
@pytest.mark.parametrize('field',['tenant_id','user_id','thread_id','session_id'])
def test_foreign_scope(action,field):
    s,a,g=setup(); p=start(g); s.foreign=replace(B,**{field:'foreign-fixture'}); a.confirmed=True
    with pytest.raises(ProposalRejected,match='JARVIS_JOURNEY_DENIED'):
        getattr(g,action)(request=FOREIGN,journey_id=p['journey_id'])
    assert g.observe(request=REQUEST,journey_id=p['journey_id'])==p

@pytest.mark.parametrize('payload',[None,{}, {'tenant_id': B.tenant_id,'user_id': B.user_id,'session_id':B.session_id,'approval':True}])
def test_client_payload_cannot_authenticate(payload):
    _,_,g=setup()
    with pytest.raises(ProposalRejected,match='JARVIS_SESSION_DENIED'):
        g.start(request=payload,turn_id=T.turn_id)

@pytest.mark.parametrize('action,phase',[('cancel','cancelled'),('disconnect','disconnected')])
def test_terminal_and_replay(action,phase):
    _,a,g=setup(); p=start(g); a.confirmed=True; confirm(g,p['journey_id'])
    terminal=getattr(g,action)(request=REQUEST,journey_id=p['journey_id'])
    assert terminal['phase']==phase and terminal['candidate_id'] is None
    assert start(g)==terminal and confirm(g,p['journey_id'])==terminal
    assert g.confirmed_candidate(request=REQUEST,journey_id=p['journey_id']) is None

@pytest.mark.parametrize('revocation',['turn','consent','confirmation'])
def test_revocation_after_confirmation(revocation):
    _,a,g=setup(); p=start(g); a.confirmed=True; confirm(g,p['journey_id'])
    if revocation=='turn': a.turn=replace(T,active=False)
    elif revocation=='consent': a.consent_changes=None
    else: a.confirmed=False
    assert g.confirmed_candidate(request=REQUEST,journey_id=p['journey_id']) is None
    assert g.observe(request=REQUEST,journey_id=p['journey_id'])['phase']=='revoked'


def test_auth_removed_and_no_fake_receipt():
    s,a,g=setup(); p=start(g); s.binding=None
    with pytest.raises(ProposalRejected,match='JARVIS_SESSION_DENIED'):
        g.cancel(request=REQUEST,journey_id=p['journey_id'])
    s.binding=B; a.turn=replace(T,active=False)
    assert g.observe(request=REQUEST,journey_id=p['journey_id'])['phase']=='revoked'


def test_concurrent_replay_and_capacity():
    _,a,g=setup(capacity=1)
    with ThreadPoolExecutor(max_workers=4) as pool:
        states=list(pool.map(lambda _:start(g),range(12)))
    assert all(p==states[0] for p in states)
    a.turn=replace(T,turn_id='other-turn')
    with pytest.raises(ProposalRejected,match='JARVIS_REGISTRY_FULL'):
        g.start(request=REQUEST,turn_id='other-turn')


def test_unknown_and_cross_scope_same_error():
    _,_,g=setup(); p=start(g)
    for req,jid in [(REQUEST,'00000000-0000-0000-0000-000000000000'),(FOREIGN,p['journey_id']),(REQUEST,'invalid')]:
        with pytest.raises(ProposalRejected,match='JARVIS_JOURNEY_DENIED'):
            g.observe(request=req,journey_id=jid)


def test_text_fallback_and_voice_cannot_confirm():
    _,a,g=setup(); a.turn=replace(T,source='text',transcript='Eu autorizo publicar em produção');a.context=replace(C,channel=RuntimeChannel.CHAT_JSON)
    p=start(g); assert p['source']=='text'; assert confirm(g,p['journey_id'])==p


def test_generated_temp_fixture_consumed_by_real_node(tmp_path):
    node=shutil.which('node')
    if not node: pytest.skip('Node unavailable')
    _,a,g=setup(); p=start(g); a.confirmed=True; q=confirm(g,p['journey_id']); z=g.cancel(request=REQUEST,journey_id=p['journey_id'])
    fixture=tmp_path/'journey.json'
    fixture.write_text(json.dumps({'proposal':p,'confirmed':q,'cancelled':z,'preview':prepare_lab_mission(actor=B,turn_id=T.turn_id,authority=a).preview()}),encoding='utf-8')
    script="""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {initialJourney,consumeJourney,journeyView,loseConnection} from './src/features/jarvis/journeyPanel.mjs';
import {initialJarvisPreview,startPreview,acceptPreview} from './src/features/jarvis/labPreview.mjs';
const f=JSON.parse(readFileSync(process.argv[1],'utf8'));
let s=consumeJourney(initialJourney(f.proposal.journey_id),f.proposal);assert.equal(s.phase,'proposal_only');
let q=consumeJourney(s,f.confirmed);assert.equal(q.phase,'execution_pending');assert.equal(journeyView(q).executionAllowed,false);
assert.equal(consumeJourney(q,f.cancelled).phase,'cancelled');const d=loseConnection(s);assert.equal(consumeJourney(d,f.confirmed),d);
const v=startPreview(initialJarvisPreview());assert.equal(acceptPreview(v,v.generation,f.preview,f.preview.intent_id).phase,'proposal_only');
"""
    result=subprocess.run([node,'--input-type=module','-e',script,str(fixture)],cwd=FRONTEND,capture_output=True,text=True,timeout=15)
    assert result.returncode==0,result.stderr


def test_real_chromium_ui_with_python_gateway():
    pw=pytest.importorskip('playwright.sync_api')
    chromium=shutil.which('chromium') or shutil.which('google-chrome')
    if not chromium: pytest.skip('Chromium unavailable')
    _,a,g=setup(); p=start(g); jid=p['journey_id']
    # DOM-only browser harness: no navigation, HTTP routes or IAM.
    html='''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><div id="root"></div>
    <script type="module">
    /* PANEL_SOURCE */
    let s=initialJourney(window.initial.journey_id);
    const render=()=>panel.render(s);
    const receive=p=>{s=consumeJourney(s,p);render()};
    const panel=mountJourneyPanel(document.querySelector('#root'),{
      onConfirm:async()=>receive(await window.confirmProposal()),
      onCancel:async()=>{s=requestCancel(s);render();receive(await window.cancelProposal())}
    });
    receive(window.initial);
    window.receive=receive;window.lose=()=>{s=loseConnection(s);render()};window.state=()=>s.phase;
    </script></html>'''
    panel=(FRONTEND/'src/features/jarvis/journeyPanel.mjs').read_text(encoding='utf-8')
    with pw.sync_playwright() as playwright:
        browser=playwright.chromium.launch(executable_path=chromium,headless=True,args=['--no-sandbox','--disable-background-networking','--disable-sync'])
        try:
            page=browser.new_page()
            page.evaluate('(p)=>{window.initial=p}',p)
            page.expose_function('confirmProposal',lambda:confirm(g,jid))
            page.expose_function('cancelProposal',lambda:g.cancel(request=REQUEST,journey_id=jid))
            page.route('**/*',lambda r:r.abort())
            page.set_content(html.replace('/* PANEL_SOURCE */',panel))
            button=page.get_by_role('button',name='Confirmar proposta (não executar)')
            pw.expect(button).to_be_enabled();pw.expect(page.get_by_role('status')).to_contain_text('Proposta disponível')
            button.click();pw.expect(button).to_be_enabled() # no receipt yet
            a.confirmed=True;button.click();pw.expect(page.get_by_role('status')).to_contain_text('não autorizada');pw.expect(button).to_be_disabled()
            q=g.observe(request=REQUEST,journey_id=jid)
            assert q['phase']=='execution_pending' and not q['execution_allowed']
            page.get_by_role('button',name='Solicitar cancelamento').click();pw.expect(page.get_by_role('status')).to_contain_text('Cancelamento confirmado')
            page.evaluate('(p)=>window.receive(p)',q);assert page.evaluate('window.state()')=='cancelled'
            assert g.confirmed_candidate(request=REQUEST,journey_id=jid) is None
        finally:browser.close()

"""Real ASGI routing/serialization with synthetic server-owned credentials."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import json
import logging
import secrets
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from fastapi import Request
from test_jarvis_journey_lab import JourneyFixture
from test_jarvis_mission_bridge_lab import B, C, T
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_http_lab import create_jarvis_lab_api, JarvisHandoffLab
from orkio_v2.services.jarvis_mission_proposal import ProposalRejected
from orkio_v2.runtime.mission_lab import Mission, Task, Approval, delegate

ROOT='/lab/jarvis/journeys'
FRONTEND=Path(__file__).resolve().parents[2]/'frontend'

class Sessions:
    def __init__(self):
        self.token=secrets.token_urlsafe(32); self.foreign_token=secrets.token_urlsafe(32)
        self.binding=B; self.foreign=replace(B,user_id='other-user')
    def authenticated_binding(self, request):
        if not isinstance(request, Request): return None
        token=request.headers.get('authorization')
        if token=='Bearer '+self.token:return self.binding
        if token=='Bearer '+self.foreign_token:return self.foreign
        return None
    @property
    def headers(self): return {'Authorization':'Bearer '+self.token}
    @property
    def foreign_headers(self): return {'Authorization':'Bearer '+self.foreign_token}

@pytest.fixture
def lab():
    s=Sessions(); a=JourneyFixture(); g=JarvisGatewayLab(sessions=s,authority=a)
    app=create_jarvis_lab_api(gateway=g,sessions=s,lab_only=True)
    with TestClient(app) as c: yield s,a,g,c

def start(s,c):
    r=c.post(ROOT,headers=s.headers,json={'turn_id':T.turn_id});assert r.status_code==200,r.text
    assert r.headers['Cache-Control']=='no-store';return r.json()

def path(p,action=None):return ROOT+'/'+p['journey_id']+('/'+action if action else '')

def confirm(s,a,c,p):
    a.confirmed=True;r=c.post(path(p,'confirm'),headers=s.headers,json={});assert r.status_code==200;return r.json()

def test_lab_only_explicit():
    s=Sessions();g=JarvisGatewayLab(sessions=s,authority=JourneyFixture())
    with pytest.raises(PermissionError): create_jarvis_lab_api(gateway=g,sessions=s)
    with pytest.raises(PermissionError): create_jarvis_lab_api(gateway=g,sessions=Sessions(),lab_only=True)

@pytest.mark.parametrize('auth',[{}, {'Authorization':'Bearer bogus'}, {'Authorization':'Basic x'}, {'X-User-Id':B.user_id,'X-Tenant-Id':B.tenant_id}])
def test_401(lab,auth):
    s,a,g,c=lab;r=c.post(ROOT,headers=auth,json={'turn_id':T.turn_id});assert r.status_code==401;assert r.headers['www-authenticate']=='Bearer';assert a.calls==0

@pytest.mark.parametrize('field',['tenant_id','user_id','session_id','thread_id','execution_allowed','approval','transcript','consent','mission_id','source'])
def test_payload_spoof(lab,field):
    s,a,g,c=lab;r=c.post(ROOT,headers=s.headers,json={'turn_id':T.turn_id,field:'SPOOF-MARKER'});assert r.status_code==422;assert 'SPOOF-MARKER' not in r.text;assert a.calls==0

@pytest.mark.parametrize('field',['tenant_id','user_id','session_id','thread_id'])
def test_cross_scope(lab,field):
    s,a,g,c=lab;p=start(s,c);s.foreign=replace(B,**{field:'foreign'})
    for action in ('confirm','cancel','disconnect'):
        assert c.post(path(p,action),headers=s.foreign_headers,json={}).status_code==403
    assert c.get(path(p),headers=s.foreign_headers).status_code==403
    assert c.get(path(p,'handoff'),headers=s.foreign_headers).status_code==403
    assert c.get(path(p),headers=s.headers).json()==p

def test_real_mission_offer_and_consumer(lab):
    s,a,g,c=lab;p=start(s,c);assert p['phase']=='proposal_only'
    assert c.get(path(p,'handoff'),headers=s.headers).status_code==403
    assert c.post(path(p,'confirm'),headers=s.headers,json={}).json()==p
    assert c.post(path(p,'confirm'),headers=s.headers,json={'approved':True}).status_code==422
    q=confirm(s,a,c,p);assert q['phase']=='execution_pending'
    receipt=c.get(path(p,'handoff'),headers=s.headers);assert receipt.status_code==200;d=receipt.json()
    assert d['candidate_id']==p['candidate_id'] and d['request_id']==C.request_id and d['intent_id']==p['intent_id']
    assert d['mission_id'] is None and d['durable'] is False and d['execution_allowed'] is False
    assert d==c.get(path(p,'handoff'),headers=s.headers).json()
    assert T.transcript not in receipt.text and B.user_id not in receipt.text and s.token not in receipt.text
    # A genuine Request object with the same credential; DG02 consumes actual Mission.
    request=Request({'type':'http','headers':[(b'authorization',('Bearer '+s.token).encode())]})
    offer=JarvisHandoffLab(g).offer(request=request,journey_id=p['journey_id']);assert offer.public()==d
    m=offer.candidate.mission;assert isinstance(m,Mission) and m.correlation_id==C.request_id
    tasks=(Task('t1','agent1','lab'),Task('t2','agent2','lab'));calls=[]
    with pytest.raises(PermissionError):delegate(offer.candidate.blocked_context,m,tasks,tuple(Approval(m,t,'synthetic') for t in tasks),{(t.agent_id,t.capability):lambda:calls.append(1) for t in tasks})
    assert calls==[]

@pytest.mark.parametrize('action,phase',[('cancel','cancelled'),('disconnect','disconnected')])
def test_terminal_replay(lab,action,phase):
    s,a,g,c=lab;p=start(s,c);confirm(s,a,c,p);q=c.post(path(p,action),headers=s.headers,json={}).json();assert q['phase']==phase
    assert start(s,c)==q and c.post(path(p,'confirm'),headers=s.headers,json={}).json()==q
    assert c.get(path(p,'handoff'),headers=s.headers).status_code==403

@pytest.mark.parametrize('kind',['turn','consent','confirmation','session'])
def test_revocation(lab,kind):
    s,a,g,c=lab;p=start(s,c);confirm(s,a,c,p)
    if kind=='turn':a.turn=replace(T,active=False)
    elif kind=='consent':a.consent_changes=None
    elif kind=='confirmation':a.confirmed=False
    else:s.binding=None
    r=c.get(path(p,'handoff'),headers=s.headers);assert r.status_code==(401 if kind=='session' else 403)
    if kind!='session': assert c.get(path(p),headers=s.headers).json()['phase']=='revoked'

def test_concurrent_replay(lab):
    s,a,g,c=lab
    with ThreadPoolExecutor(max_workers=4) as ex:states=list(ex.map(lambda _:start(s,c),range(12)))
    assert all(x==states[0] for x in states)

def test_no_approval_route(lab):
    s,a,g,c=lab;p=start(s,c);assert c.post(path(p,'execute'),headers=s.headers,json={}).status_code==404

def test_real_node_consumes_http_payload(lab,tmp_path):
    node=shutil.which('node');
    if not node:pytest.skip('node unavailable')
    s,a,g,c=lab;p=start(s,c);q=confirm(s,a,c,p);r=c.get(path(p,'handoff'),headers=s.headers).json();z=c.post(path(p,'cancel'),headers=s.headers,json={}).json()
    f=tmp_path/'api.json';f.write_text(json.dumps([p,q,r,z]))
    script="""
import assert from 'node:assert/strict';import {readFileSync} from 'node:fs';
import {initialJourney,consumeJourney} from './src/features/jarvis/journeyPanel.mjs';
import {validateHandoff} from './src/features/jarvis/labHttpClient.mjs';
const [p,q,r,z]=JSON.parse(readFileSync(process.argv[1]));let s=consumeJourney(initialJourney(p.journey_id),p);assert.equal(validateHandoff(s,r),null);s=consumeJourney(s,q);assert.equal(validateHandoff(s,r).executionAllowed,false);assert.equal(validateHandoff(s,{...r,mission_id:'fake'}),null);s=consumeJourney(s,z);assert.equal(validateHandoff(s,r),null);
"""
    res=subprocess.run([node,'--input-type=module','-e',script,str(f)],cwd=FRONTEND,capture_output=True,text=True,timeout=15);assert res.returncode==0,res.stderr


def _browser_server_config(app):
    import uvicorn
    # Uvicorn's default dictConfig rewires process-global loggers (including
    # pytest capture handlers). Even with log_config=None, log_level and
    # access_log=False mutate named loggers. Leave logging to the test runner.
    return uvicorn.Config(app, log_config=None, log_level=None,
                          access_log=True, lifespan='off')


def _logging_state():
    names = ('uvicorn', 'uvicorn.error', 'uvicorn.access', 'uvicorn.asgi')
    loggers = [logging.getLogger(), *(logging.getLogger(n) for n in names)]
    return tuple((tuple(logger.handlers), logger.level, logger.propagate,
                  logger.disabled, tuple(logger.filters)) for logger in loggers)


def test_browser_server_config_preserves_capture_and_handlers(caplog):
    # Runs even when Chromium navigation is blocked. Test real Config, not a mock.
    s=Sessions(); a=JourneyFixture(); g=JarvisGatewayLab(sessions=s,authority=a)
    app=create_jarvis_lab_api(gateway=g,sessions=s,lab_only=True)
    logger=logging.getLogger('uvicorn.error.orkio.jarvis_r07')
    with caplog.at_level(logging.INFO, logger=logger.name):
        before=_logging_state()
        config=_browser_server_config(app)
        config.load()
        assert _logging_state()==before
        logger.info('JARVIS_LOG_CAPTURE_R07')
        assert any(r.getMessage()=='JARVIS_LOG_CAPTURE_R07' for r in caplog.records)


def test_authenticated_jarvis_enters_real_dg02_mission_store(lab,tmp_path):
    from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore
    s,a,g,c=lab
    p=start(s,c); jid=p['journey_id']
    request=Request({'type':'http','headers':[(b'authorization',('Bearer '+s.token).encode())]})
    foreign=Request({'type':'http','headers':[(b'authorization',('Bearer '+s.foreign_token).encode())]})

    class StoreAuthority:
        # Synthetic server-owned context; independent persistence permission,
        # never execution approval. Do not use client payload or public receipt.
        def __init__(self): self.allow_persistence=True
        def turn(self, req, journey_id):
            if s.authenticated_binding(req)!=B or journey_id!=jid: return None
            return replace(a.context, internal_persistence_allowed=self.allow_persistence,
                           execution_allowed=False, external_write_allowed=False)
        def team(self, mission):
            return (Assignment('factory-fixture','app.preview'), Assignment('worker-fixture','queue.preview'))

    authority=StoreAuthority()
    db=tmp_path/'mission.sqlite'
    def reopen(): return MissionStore(db,gateway=g,authority=authority)
    store=reopen()
    with pytest.raises(PermissionError): store.admit(request,jid)
    confirm(s,a,c,p)
    offer=JarvisHandoffLab(g).offer(request=request,journey_id=jid)
    authority.allow_persistence=False
    with pytest.raises(PermissionError): store.admit(request,jid)
    authority.allow_persistence=True
    with pytest.raises(ProposalRejected): store.admit(foreign,jid)
    items=store.admit(request,jid)
    assert len(items)==2 and all(i.mission==offer.candidate.mission for i in items)
    assert all(i.state=='awaiting_approval' for i in items)
    assert items[0].mission.correlation_id==C.request_id
    assert len({i.payload_sha256 for i in items})==2
    assert reopen().pending(request,jid)==items==store.admit(request,jid)
    assert offer.public()['execution_allowed'] is False
    assert offer.candidate.blocked_context.internal_persistence_allowed is False
    # Cancellation of the store is a separate server-side action. No dispatcher.
    store.cancel(request,jid)
    assert reopen().pending(request,jid)==()
    with pytest.raises(PermissionError): store.admit(request,jid)
    a.confirmed=False
    with pytest.raises((ProposalRejected,PermissionError)): store.admit(request,jid)


def test_real_browser_loopback_api():
    """Real browser and ephemeral loopback HTTP, no external connections.

    Skip only when the environment denies bind/navigation. No mock fetch used.
    """
    import socket
    import threading
    import time
    import uvicorn
    from fastapi.responses import HTMLResponse
    pw=pytest.importorskip('playwright.sync_api')
    chromium=shutil.which('chromium') or shutil.which('google-chrome')
    if not chromium:pytest.skip('Chromium unavailable')
    s=Sessions();a=JourneyFixture();g=JarvisGatewayLab(sessions=s,authority=a)
    app=create_jarvis_lab_api(gateway=g,sessions=s,lab_only=True)
    panel=(FRONTEND/'src/features/jarvis/journeyPanel.mjs').read_text()
    client=(FRONTEND/'src/features/jarvis/labHttpClient.mjs').read_text()
    # Module text loaded by the test server only; credential injected by fixture
    # into browser memory, not persisted in HTML, source, or logs.
    from fastapi.responses import Response
    @app.get('/test-panel.mjs')
    def test_panel():return Response(panel,media_type='text/javascript')
    @app.get('/test-client.mjs')
    def test_client():return Response(client,media_type='text/javascript')
    @app.get('/')
    def page():return HTMLResponse('''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><main id="root"></main><script type="module">
import {initialJourney,consumeJourney,requestCancel,mountJourneyPanel} from '/test-panel.mjs';
import {createLabJarvisClient,validateHandoff} from '/test-client.mjs';
window.startLab=async(token,turn)=>{let c=createLabJarvisClient({bearer:()=>token});let p=await c.start(turn);let s=consumeJourney(initialJourney(p.journey_id),p);let panel=mountJourneyPanel(document.querySelector('#root'),{onConfirm:async()=>{s=consumeJourney(s,await c.confirm(p.journey_id));panel.render(s)},onCancel:async()=>{s=requestCancel(s);panel.render(s);s=consumeJourney(s,await c.cancel(p.journey_id));panel.render(s)}});panel.render(s);window.readOffer=async()=>validateHandoff(s,await c.handoff(p.journey_id));window.phase=()=>s.phase;window.observe=async()=>{s=consumeJourney(s,await c.observe(p.journey_id));panel.render(s)};};
</script></html>''')
    sock=socket.socket();server=None;thread=None
    logging_before=_logging_state()
    try:
        try:sock.bind(('127.0.0.1',0));sock.listen(32)
        except OSError as exc:pytest.skip(f'Loopback bind unavailable: {exc.__class__.__name__}')
        port=sock.getsockname()[1];origin=f'http://127.0.0.1:{port}'
        server=uvicorn.Server(_browser_server_config(app))
        thread=threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True);thread.start()
        for _ in range(100):
            if server.started:break
            time.sleep(.02)
        assert server.started,'lab server failed to start'
        with pw.sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=chromium,headless=True,args=['--no-sandbox','--disable-background-networking','--disable-sync'])
            try:
                page=browser.new_page(); page.route('**/*',lambda route:route.continue_() if route.request.url.startswith(origin+'/') else route.abort())
                try:page.goto(origin+'/',timeout=5000)
                except pw.Error as exc:
                    if any(x in str(exc) for x in ('ERR_BLOCKED_BY_ADMINISTRATOR','ERR_BLOCKED_BY_CLIENT','ERR_NETWORK_ACCESS_DENIED')):pytest.skip('Browser loopback navigation blocked by environment: '+str(exc).splitlines()[0])
                    raise
                page.wait_for_function('typeof window.startLab === "function"',timeout=5000)
                page.evaluate('([t,id])=>window.startLab(t,id)',[s.token,T.turn_id])
                button=page.get_by_role('button',name='Confirmar proposta (não executar)');pw.expect(button).to_be_enabled();button.click();pw.expect(button).to_be_enabled()
                a.confirmed=True;button.click();pw.expect(page.get_by_role('status')).to_contain_text('não autorizada');assert page.evaluate('window.readOffer()')['durable'] is False
                page.get_by_role('button',name='Solicitar cancelamento').click();pw.expect(page.get_by_role('status')).to_contain_text('Cancelamento confirmado')
                assert page.evaluate('window.phase()')=='cancelled'
            finally:browser.close()
    finally:
        if server:server.should_exit=True
        if thread:thread.join(timeout=5)
        sock.close()
        assert _logging_state()==logging_before, 'browser server changed process logging'

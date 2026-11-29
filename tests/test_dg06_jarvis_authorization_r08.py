"""Real DG04 ASGI, DG02 persisted mission, DG06 native ledger, DG07 inert worker.
Synthetic users, turn/consent authority and disposable SQLite only.
"""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import sqlite3
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from orkio_v2.models import NativeSession
from orkio_v2.services.dg06_mission_gate_r07 import DENIED
from orkio_v2.services.dg06_document_grant_r06 import DocumentGrantLedger
from efata_dg06_lab.jarvis_authorization_r08 import create_authorized_jarvis_lab
from test_dg07_authorized_worker_r07_v2 import composed
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified

@pytest.fixture
def vertical(composed):
    x=composed;p=x.reopen(); a=x.a
    # Bind the HTTP bearer to the real native session, not arbitrary actor headers.
    # Turn, proposal confirmation and team remain synthetic server-owned fixtures.
    def authenticate(req):
        if not isinstance(req,Request):return None
        parts=req.headers.get('authorization','').split(' ')
        if len(parts)!=2 or parts[0].lower()!='bearer':return None
        try:
            principal,sid=p.ledger._native(token=parts[1])
            if (principal.tenant_id,principal.user_id,sid)==(a.binding.tenant_id,a.binding.user_id,a.binding.session_id):return a.binding
        except Exception:pass
        return None
    a.authenticated_binding=authenticate
    a.turn=lambda req,jid:a.context if jid==x.jid and authenticate(req)==a.binding else None
    state=SimpleNamespace(intent=x.intent)
    def build():
        return create_authorized_jarvis_lab(gateway=p.ms.gateway,sessions=a,missions=p.ms,approvals=p.ledger,
            queue=p.store,intent_for=lambda _:state.intent,cookie_name='session',lab_only=True)
    app=build();client=TestClient(app)
    def headers(token=None,cookie=None):
        return {'Authorization':'Bearer '+(x.n.s.req if token is None else token),'Cookie':'session='+(x.n.s.req if cookie is None else cookie)}
    path='/lab/jarvis/journeys/'+x.jid+'/tasks/'+x.item.task.task_id+'/complete-inert'
    yield SimpleNamespace(x=x,p=p,state=state,build=build,client=client,headers=headers,path=path)
    client.close()

def denied(response):
    assert response.status_code==403,response.text
    assert response.json()=={'detail':DENIED}

def test_http_inert_completion_and_replay(vertical):
    v=vertical;x=v.x
    # Exercise DG04's existing actual HTTP adapter in the same ASGI application.
    q=v.client.post('/lab/jarvis/journeys',headers=v.headers(),json={'turn_id':'turn'})
    assert q.status_code==200 and q.json()['journey_id']==x.jid
    assert v.client.get('/lab/jarvis/journeys/'+x.jid+'/handoff',headers=v.headers()).status_code==200
    rid=x.approve(x.intent);r=v.client.post(v.path,headers=v.headers(),json={'approval_id':rid})
    assert r.status_code==200,r.text
    assert r.json()['status']=='SYNTHETIC_COMPLETED' and r.json()['execution_allowed'] is False and r.json()['approval_ref']==rid
    assert r.headers['Cache-Control']=='no-store'
    state=x.snapshot();assert len(state['dg07_receipt'])==1
    assert {row['task']:row['state'] for row in state['dg07_task']}=={x.item.task.task_id:'done',x.other.task.task_id:'queued'}
    denied(v.client.post(v.path,headers=v.headers(),json={'approval_id':rid}))
    with TestClient(v.build()) as fresh:denied(fresh.post(v.path,headers=v.headers(),json={'approval_id':rid}))
    assert x.snapshot()==state

@pytest.mark.parametrize('case',['missing','forged','requested','expired','revoked','wrong_bearer','wrong_cookie','tenant','cancelled','payload','fence','factory'])
def test_http_denials_before_queue_mutation(vertical,case):
    v=vertical;x=v.x; path=v.path; h=v.headers()
    rid=x.approve(x.intent) if case not in ('missing','requested') else ('0'*32 if case=='missing' else v.p.ledger.request(x.intent))
    if case=='forged':rid='1'*32
    if case=='expired':x.n.x.state.now+=timedelta(minutes=5)
    if case=='revoked':v.p.ledger.revoke(rid,x.intent)
    if case=='wrong_bearer':h=v.headers(token=x.n.s.hum)
    if case=='wrong_cookie':h=v.headers(cookie=x.n.s.hum)
    if case=='tenant':x.a.binding=replace(x.a.binding,tenant_id='other')
    if case=='cancelled':x.a.active=False
    if case=='payload':v.state.intent=replace(x.intent,payload_sha256='a'*64)
    if case=='fence':x.n.x.state.fence=2
    if case=='factory':path=path.replace(x.item.task.task_id,x.other.task.task_id)
    before=x.snapshot()
    denied(v.client.post(path,headers=h,json={'approval_id':rid}))
    assert x.snapshot()==before
    with sqlite3.connect(v.p.ledger.path) as db:assert db.execute('SELECT COUNT(*) FROM mission_gate_use_r07').fetchone()==(0,)

def test_http_extra_payload_does_not_authorize(vertical):
    v=vertical;before=v.x.snapshot();r=v.client.post(v.path,headers=v.headers(),json={'approval_id':'0'*32,'execution_allowed':True})
    assert r.status_code==422 and r.json()=={'detail':'JARVIS_INVALID_PAYLOAD'} and v.x.snapshot()==before

def test_document_gate_consumer_denied(vertical,monkeypatch):
    v=vertical;seen=[];original=DocumentGrantLedger.evaluate
    def observe(self,doc):seen.append(doc);return original(self,doc)
    monkeypatch.setattr(DocumentGrantLedger,'evaluate',observe)
    path='/lab/jarvis/journeys/'+v.x.jid+'/documents/doc'
    denied(v.client.get(path,headers=v.headers()));assert seen==['doc']
    denied(v.client.get(path,headers=v.headers(cookie=v.x.n.s.hum)));assert seen==['doc']

def test_lab_only_guard(vertical):
    v=vertical;p=v.p
    with pytest.raises(PermissionError):create_authorized_jarvis_lab(gateway=p.ms.gateway,sessions=v.x.a,missions=p.ms,approvals=p.ledger,queue=p.store,intent_for=lambda _:v.x.intent,cookie_name='session')

def test_revoke_after_admission_before_claim(vertical,monkeypatch):
    from orkio_v2.services.dg06_mission_gate_r07 import MissionGate
    v=vertical;x=v.x;rid=x.approve(x.intent);before=x.snapshot();original=MissionGate.consume
    def revoke_after(self,*args,**kwargs):
        receipt=original(self,*args,**kwargs)
        v.p.ledger.revoke(rid,x.intent)
        return receipt
    monkeypatch.setattr(MissionGate,'consume',revoke_after)
    denied(v.client.post(v.path,headers=v.headers(),json={'approval_id':rid}))
    assert x.snapshot()==before
    # Failure after admission is terminal; cannot silently reset replay protection.
    with sqlite3.connect(v.p.ledger.path) as db:assert db.execute('SELECT COUNT(*) FROM mission_gate_use_r07').fetchone()==(1,)


def test_factory_and_dispatch_remain_blocked(vertical):
    from orkio_v2.runtime.mission_store_lab import MissionAccess, VerifiedDispatchApproval
    from orkio_v2.services.dg06_approval_lab import Intent
    v=vertical;x=v.x;p=v.p
    rid=x.approve(x.intent);approval=p.ledger.execution_approval(x.intent)
    assert approval.approval_id==rid and approval.execution_allowed is False
    # Project the actual immutable receipt into the DG02 expected contract. The
    # adapter does not grant execution or ratify G1, and DG02 must deny it.
    req=Request({'type':'http','headers':[(k.lower().encode(),value.encode()) for k,value in v.headers().items()]})
    c=p.ms.gateway.confirmed_candidate(request=req,journey_id=x.jid)
    class Port:
        def current_access(self,request,mission_id):
            if request is not req or mission_id!=x.item.mission.mission_id:return None
            return MissionAccess(replace(x.a.context,execution_allowed=True),c.intent.content_digest,c.consent_evidence_id)
        def verified_approval(self,item):
            a=p.ledger.execution_approval(x.intent)
            if a is None:return None
            return VerifiedDispatchApproval(a.approval_id,x.intent.payload_sha256,a.approver_id,a.expires_at,a.execution_allowed)
    # Synthetic turn execution flag isolates the first mismatch at the immutable
    # producer receipt. No real execution flag is set in the HTTP composition.
    p.ms.dispatch_authority=Port()
    before=x.snapshot()
    with pytest.raises(PermissionError,match='dispatch denied'):p.ms.prepare_dispatch(req,x.item.mission.mission_id,x.item.task.task_id)
    with sqlite3.connect(p.ms.path) as db:assert db.execute('SELECT COUNT(*) FROM dispatch_receipt').fetchone()==(0,)
    t=x.other.task;i=replace(x.intent,payload_sha256=x.other.payload_sha256,binding=replace(x.intent.binding,task_id=t.task_id,agent_id=t.agent_id,candidate=replace(x.intent.binding.candidate,plugin_id=t.capability)))
    with pytest.raises(PermissionError):p.ledger.request(i)
    assert x.snapshot()==before


def test_missing_http_approval_field(vertical):
    v=vertical;before=v.x.snapshot();r=v.client.post(v.path,headers=v.headers(),json={})
    assert r.status_code==422 and r.json()=={'detail':'JARVIS_INVALID_PAYLOAD'} and v.x.snapshot()==before

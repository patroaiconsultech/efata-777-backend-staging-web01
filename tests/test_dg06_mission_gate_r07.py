import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import sqlite3
import pytest
import httpx
from fastapi import FastAPI
from sqlalchemy.orm import Session
from orkio_v2.models import NativeSession
from orkio_v2.runtime.mission_store_lab import MissionStore, Assignment
from orkio_v2.runtime.contracts import RuntimeRouteFamily
from orkio_v2.services.dg06_approval_lab import Intent
from orkio_v2.services.dg06_mission_gate_r07 import MissionGate,lab_router,DENIED
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified
from test_dg06_document_grant_r06 import docs

@pytest.fixture
def gate_fixture(native,tmp_path):
    n=native
    a=n.x.state.a
    turn=replace(a.turn,route_family=RuntimeRouteFamily.DIRECT_AGENT,internal_persistence_allowed=True)
    n.x.state.a=replace(a,turn=turn)
    candidate=SimpleNamespace(mission=a.mission,intent=SimpleNamespace(content_digest='a'*64),consent_evidence_id='synthetic-consent')
    # Explicit synthetic consent/turn adapter. The actual MissionStore persists task rows.
    gateway=SimpleNamespace(confirmed_candidate=lambda **_:candidate)
    source=SimpleNamespace(turn=lambda *_:turn,team=lambda _:(Assignment('chair','catalog.read'),Assignment('worker','dg03.sql.transition.v1')))
    store=MissionStore(tmp_path/'mission.db',gateway=gateway,authority=source)
    item,factory_item=store.admit(object(),'journey')
    n.x.state.a=replace(n.x.state.a,task=item.task)
    b=replace(n.i.binding,task_id=item.task.task_id,candidate=replace(n.i.binding.candidate,plugin_id='catalog.read'))
    state=SimpleNamespace(intent=Intent(b,'execution',item.payload_sha256,1))
    g=MissionGate(ledger=n.l,store=store,intent_for=lambda _:state.intent,cookie_name='session')
    app=FastAPI();app.include_router(lab_router(g))
    def http(method,path,body=None,token=None):
        async def call():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
                return await client.request(method,path,json=body,headers={'Cookie':'session='+ (n.s.req if token is None else token)})
        return asyncio.run(call())
    path='/lab/dg06/v1/tenants/tenant/journeys/journey/tasks/'+item.task.task_id+'/admit'
    def issue():
        rid=n.l.request(state.intent);n.l.approve(rid,state.intent);return rid
    return SimpleNamespace(n=n,store=store,g=g,item=item,factory_item=factory_item,state=state,issue=issue,http=http,path=path)

def deny(r):
    assert r.status_code==403 and r.json()=={'detail':DENIED}

def test_http_real_mission_and_single_use(gate_fixture):
    x=gate_fixture; rid=x.issue();r=x.http('POST',x.path,{'approval_id':rid})
    assert r.status_code==200,r.text
    assert r.json()['admitted'] is True and r.json()['execution_allowed'] is False
    assert r.json()['payload_sha256']==x.item.payload_sha256
    deny(x.http('POST',x.path,{'approval_id':rid}))
    with sqlite3.connect(x.n.l.path) as db: assert db.execute('SELECT COUNT(*) FROM mission_gate_use_r07').fetchone()==(1,)
    # Recreating gate cannot reset consumption.
    fresh=MissionGate(ledger=x.n.l,store=x.store,intent_for=lambda _:x.state.intent,cookie_name='session')
    with pytest.raises(PermissionError):fresh.consume(SimpleNamespace(cookies={'session':x.n.s.req}),tenant='tenant',journey='journey',task=x.item.task.task_id,approval_id=rid)

@pytest.mark.parametrize('mode',['cross-tenant','forged','expired','revoked','missing','requested','wrong-session','bad-cookie','cancelled','fence','payload','task','factory-capability'])
def test_http_denials(gate_fixture,mode):
    x=gate_fixture; n=x.n; path=x.path; token=None
    rid=x.issue() if mode not in ('missing','requested') else (n.l.request(x.state.intent) if mode=='requested' else '0'*32)
    if mode=='cross-tenant':path=path.replace('/tenant/','/other/')
    if mode=='forged':rid='1'*32
    if mode=='expired':n.x.state.now+=timedelta(minutes=5)
    if mode=='revoked':n.l.revoke(rid,x.state.intent)
    if mode=='wrong-session':token=n.s.hum
    if mode=='bad-cookie':token='forged'
    if mode=='cancelled':x.store.cancel(object(),'journey')
    if mode=='fence':n.x.state.fence=2
    if mode=='payload':x.state.intent=replace(x.state.intent,payload_sha256='b'*64)
    if mode=='task':path=path.replace(x.item.task.task_id,'other')
    if mode=='factory-capability':x.state.intent=replace(x.state.intent,binding=replace(x.state.intent.binding,candidate=replace(x.state.intent.binding.candidate,plugin_id='dg03.sql.transition.v1')))
    deny(x.http('POST',path,{'approval_id':rid},token))
    with sqlite3.connect(n.l.path) as db:assert db.execute('SELECT COUNT(*) FROM mission_gate_use_r07').fetchone()==(0,)

def test_session_revocation(gate_fixture):
    x=gate_fixture;rid=x.issue()
    with Session(x.n.x.lab.engine) as db:db.get(NativeSession,x.n.s.req_id).revoked_at=x.n.x.state.now;db.commit()
    deny(x.http('POST',x.path,{'approval_id':rid}))

def test_document_http_even_matched_grants(docs,tmp_path,monkeypatch):
    n,l,approve=docs;approve()
    # Reuse actual persistent DocumentGrantLedger; no blob or content route is attached.
    store=MissionStore(tmp_path/'unused.db',gateway=None,authority=None)
    g=MissionGate(ledger=n.l,store=store,intent_for=lambda _:None,cookie_name='session')
    evaluate=Mock(wraps=g.documents.evaluate);monkeypatch.setattr(g.documents,'evaluate',evaluate)
    app=FastAPI();app.include_router(lab_router(g))
    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            for tenant,doc in [('tenant','doc'),('tenant','missing'),('other','doc')]:
                deny(await c.get(f'/lab/dg06/v1/tenants/{tenant}/documents/{doc}',headers={'Cookie':'session='+n.s.req}))
    asyncio.run(call());assert evaluate.call_count==2


def test_reissue_does_not_reset_consumption(gate_fixture):
    x=gate_fixture;rid=x.issue();assert x.http('POST',x.path,{'approval_id':rid}).status_code==200
    x.n.l.revoke(rid,x.state.intent)
    new=x.issue();assert new!=rid
    deny(x.http('POST',x.path,{'approval_id':new}))


def test_real_persisted_factory_task_not_supported(gate_fixture):
    x=gate_fixture;rid=x.issue()
    assert x.factory_item.task.capability=='dg03.sql.transition.v1'
    deny(x.http('POST',x.path.replace(x.item.task.task_id,x.factory_item.task.task_id),{'approval_id':rid}))
    with sqlite3.connect(x.n.l.path) as db:assert db.execute('SELECT COUNT(*) FROM mission_gate_use_r07').fetchone()==(0,)

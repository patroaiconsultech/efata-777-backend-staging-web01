from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sqlite3
from hashlib import sha256
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from orkio_v2.models import NativeSession, ThreadParticipant, Membership
from orkio_v2.runtime.mission_store_lab import MissionStore, Assignment, MissionAccess
from orkio_v2.services.dg06_sandbox_approval_r09 import SandboxApproval, SandboxScope, CAPABILITY
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified

@pytest.fixture
def sandbox(native,tmp_path):
    n=native; a=n.x.state.a
    n.x.state.now=datetime.now(timezone.utc)
    with Session(n.x.lab.engine) as db:
        for sid in (n.s.req_id,n.s.hum_id):
            s=db.get(NativeSession,sid);s.created_at=n.x.state.now-timedelta(seconds=1);s.expires_at=n.x.state.now+timedelta(hours=1)
            if sid==n.s.hum_id:s.mfa_verified_at=n.x.state.now
        db.scalar(select(ThreadParticipant)).allowed_agent_ids=['chair','factory'];db.commit()
    turn=replace(a.turn,internal_persistence_allowed=True)
    state=SimpleNamespace(turn=turn,scope=SandboxScope(turn,sha256(b'prd fixture').hexdigest(),sha256(b'source manifest fixture').hexdigest(),1,b'prd fixture',b'source manifest fixture'))
    req=object(); candidate=SimpleNamespace(mission=a.mission,intent=SimpleNamespace(content_digest='c'*64),consent_evidence_id='synthetic-consent')
    class Port:
        def turn(self,r,j):return state.turn if r is req and j=='journey' else None
        def team(self,m):return (Assignment('chair','catalog.read'),Assignment('factory',CAPABILITY))
        def current_access(self,r,mid):return MissionAccess(state.turn,'c'*64,'synthetic-consent') if r is req and mid==a.mission.mission_id else None
        def verified_approval(self,item):return state.gate.verified_approval(item)
    port=Port();store=MissionStore(tmp_path/'mission.db',gateway=SimpleNamespace(confirmed_candidate=lambda **_:candidate),authority=port,dispatch_authority=port)
    other,item=store.admit(req,'journey')
    def make():return SandboxApproval(native=n.l,missions=store,scope_for=lambda _:state.scope,lab_only=True)
    state.gate=make()
    def approve():
        rid=state.gate.request(item,requester_token=n.s.req);state.gate.approve(item,rid,confirmed_digest=state.gate.describe(item,requester_token=n.s.req),approver_token=n.s.hum);return rid
    def dispatch():return store.prepare_dispatch(req,item.mission.mission_id,item.task.task_id)
    def counts():
        with sqlite3.connect(n.l.path) as db: c=db.execute('SELECT COUNT(*) FROM sandbox_claim_r09').fetchone()[0]
        with sqlite3.connect(store.path) as db:d=db.execute('SELECT COUNT(*) FROM dispatch_receipt').fetchone()[0]
        return c,d
    return SimpleNamespace(n=n,state=state,store=store,item=item,other=other,make=make,approve=approve,dispatch=dispatch,counts=counts,req=req)

def test_persisted_dispatch_claim_reopen_revoke(sandbox):
    x=sandbox;g=x.state.gate
    with pytest.raises(PermissionError):x.dispatch()
    rid=x.approve();task=x.dispatch();assert task.approval_id==rid
    assert x.dispatch()==task and x.counts()==(0,1)
    g=x.make();claim=g.claim(task,fence=1);assert g.verify_claim(task,claim,fence=1)
    assert x.counts()==(1,1)
    with pytest.raises(PermissionError):x.make().claim(task,fence=1)
    with pytest.raises(PermissionError):x.dispatch()
    g.revoke(rid,approver_token=x.n.s.hum);assert not g.verify_claim(task,claim,fence=1)
    with pytest.raises(PermissionError):g.request(x.item,requester_token=x.n.s.req)
    with sqlite3.connect(x.n.l.path) as db:
        assert db.execute('SELECT transition FROM approval_event ORDER BY seq').fetchall()==[(t,) for t in ['SANDBOX_REQUESTED','SANDBOX_APPROVED','SANDBOX_CLAIMED','SANDBOX_REVOKED']]

def test_requested_not_approval(sandbox):
    x=sandbox;g=x.state.gate;rid=g.request(x.item,requester_token=x.n.s.req)
    with pytest.raises(PermissionError):x.dispatch()
    with pytest.raises(PermissionError):g.approve(x.item,rid,confirmed_digest='f'*64,approver_token=x.n.s.hum)
    assert x.counts()==(0,0)

@pytest.mark.parametrize('mode',['self','forged','no-mfa','foreign-requester','expired','revoked','logout','agent','membership','scope','fence','source','prd','external','nonlab','cancelled','turn'])
def test_dispatch_denials(sandbox,mode):
    x=sandbox;g=x.state.gate;n=x.n
    if mode in ('self','forged','no-mfa'):
        rid=g.request(x.item,requester_token=x.n.s.req);digest=g.describe(x.item,requester_token=x.n.s.req)
        if mode=='self':n.s.hum=n.s.req
        if mode=='forged':n.s.hum='bogus'
        if mode=='no-mfa':
            with Session(n.x.lab.engine) as db:db.get(NativeSession,n.s.hum_id).mfa_verified_at=None;db.commit()
        with pytest.raises(PermissionError):g.approve(x.item,rid,confirmed_digest=digest,approver_token=n.s.hum)
    elif mode=='foreign-requester':
        n.s.req='bogus'
        with pytest.raises(PermissionError):g.request(x.item,requester_token=x.n.s.req)
    else:
        rid=x.approve()
        if mode=='expired':n.x.state.now+=timedelta(minutes=6)
        if mode=='revoked':g.revoke(rid,approver_token=x.n.s.hum)
        if mode in ('logout','agent','membership'):
            with Session(n.x.lab.engine) as db:
                if mode=='logout':db.get(NativeSession,n.s.req_id).revoked_at=n.x.state.now
                if mode=='agent':db.scalar(select(ThreadParticipant)).allowed_agent_ids=['chair']
                if mode=='membership':db.scalar(select(Membership).where(Membership.user_id=='user')).active=False
                db.commit()
        if mode=='scope':x.state.scope=replace(x.state.scope,output_scope='arbitrary')
        if mode=='fence':x.state.scope=replace(x.state.scope,fence=2)
        if mode=='source':x.state.scope=replace(x.state.scope,source_sha256='d'*64)
        if mode=='prd':x.state.scope=replace(x.state.scope,prd_sha256='d'*64)
        if mode=='external':x.state.scope=replace(x.state.scope,turn=replace(x.state.turn,external_write_allowed=True))
        if mode=='nonlab':x.state.scope=replace(x.state.scope,environment='PROD')
        if mode=='cancelled':x.store.cancel(x.req,'journey')
        if mode=='turn':x.state.scope=replace(x.state.scope,turn=replace(x.state.turn,tenant_id='other'))
    with pytest.raises(PermissionError):x.dispatch()
    assert x.counts()==(0,0)

def test_cross_tenant_and_non_factory(sandbox):
    x=sandbox;g=x.state.gate
    for item in (x.other,replace(x.item,mission=replace(x.item.mission,tenant_id='other')),replace(x.item,payload_sha256='e'*64)):
        with pytest.raises(PermissionError):g.request(item,requester_token=x.n.s.req)
        assert g.verified_approval(item) is None
    assert x.counts()==(0,0)

@pytest.mark.parametrize('mode',['forged','fence','revoked','cancelled','altered','no_receipt'])
def test_claim_denied(sandbox,mode):
    from orkio_v2.runtime.mission_store_lab import MissionTaskV1
    x=sandbox;g=x.state.gate;rid=x.approve()
    task=MissionTaskV1(replace(x.item,state='dispatch_ready'),rid) if mode=='no_receipt' else x.dispatch()
    if mode=='forged':task=replace(task,approval_id='0'*32)
    if mode=='revoked':g.revoke(rid,approver_token=x.n.s.hum)
    if mode=='cancelled':x.store.cancel(x.req,'journey')
    if mode=='altered':task=replace(task,item=replace(task.item,payload_sha256='e'*64))
    with pytest.raises(PermissionError):g.claim(task,fence=2 if mode=='fence' else 1)
    assert x.counts()[0]==0


def test_http_confirmation_to_real_dispatch(sandbox):
    import asyncio
    import httpx
    from fastapi import FastAPI
    from orkio_v2.services.dg06_sandbox_approval_r09 import lab_approval_router
    x=sandbox; g=x.state.gate;n=x.n
    app=FastAPI();app.include_router(lab_approval_router(g,resolve_item=lambda *args:x.item))
    path=f'/lab/dg06/sandbox/v1/tenant/{x.item.mission.mission_id}/{x.item.task.task_id}'
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
            def headers(t):return {'Authorization':'Bearer '+t}
            assert (await c.post(path.replace('/tenant/','/other/')+'/request',headers=headers(n.s.req))).status_code==403
            assert (await c.post(path+'/request',headers=headers('forged'))).status_code==403
            r=await c.post(path+'/request',headers=headers(n.s.req));assert r.status_code==200,r.text
            body={k:r.json()[k] for k in ('approval_id','confirmed_digest')}
            assert (await c.get(path+'/review/'+body['approval_id'],headers=headers(n.s.req))).status_code==403
            review=await c.get(path+'/review/'+body['approval_id'],headers=headers(n.s.hum));assert review.status_code==200,review.text
            assert review.json()['confirmed_digest']==body['confirmed_digest'] and review.json()['capability']==CAPABILITY
            assert (await c.post(path+'/confirm',json=body|{'execution_allowed':True},headers=headers(n.s.hum))).status_code==422
            assert (await c.post(path+'/confirm',json=body,headers=headers(n.s.req))).status_code==403
            assert (await c.post(path+'/confirm',json=body,headers=headers('forged'))).status_code==403
            r=await c.post(path+'/confirm',json=body,headers=headers(n.s.hum));assert r.status_code==200,r.text
            assert (await c.post(path+'/confirm',json=body,headers=headers(n.s.hum))).status_code==403
    asyncio.run(run());task=x.dispatch();claim=g.claim(task,fence=1);assert g.verify_claim(task,claim,fence=1)


def test_concurrent_claim_one_writer(sandbox,tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import create_engine
    x=sandbox;n=x.n;g=x.state.gate;rid=x.approve();task=x.dispatch()
    # File IAM DB for independent connections and threads, copied from local fixture.
    engine=create_engine('sqlite:///'+str(tmp_path/'iam-concurrent.db'))
    with n.x.lab.engine.connect() as src,engine.connect() as dst:
        src.connection.driver_connection.backup(dst.connection.driver_connection)
    n.l.sessions=lambda:Session(engine)
    def try_claim(_):
        try:return x.make().claim(task,fence=1)
        except PermissionError:return None
    try:
        with ThreadPoolExecutor(max_workers=4) as pool: claims=list(pool.map(try_claim,range(8)))
        wins=[c for c in claims if c is not None]
        assert len(wins)==1 and wins[0].approval_id==rid and g.verify_claim(task,wins[0],fence=1)
        assert x.counts()==(1,1)
    finally:engine.dispose()

@pytest.mark.parametrize('mode',['ttl','approver-logout','bytes','fake-claim'])
def test_revalidate_at_output(sandbox,mode):
    x=sandbox;g=x.state.gate;n=x.n;x.approve();task=x.dispatch();claim=g.claim(task,fence=1)
    if mode=='ttl':n.x.state.now+=timedelta(minutes=6)
    if mode=='approver-logout':
        with Session(n.x.lab.engine) as db:db.get(NativeSession,n.s.hum_id).revoked_at=n.x.state.now;db.commit()
    if mode=='bytes':x.state.scope=replace(x.state.scope,prd_bytes=b'changed')
    if mode=='fake-claim':claim=replace(claim,claim_id='0'*32)
    assert not g.verify_claim(task,claim,fence=1)

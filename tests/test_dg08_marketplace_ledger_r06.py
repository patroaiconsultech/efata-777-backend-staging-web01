from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import sqlite3
import pytest
from sqlalchemy import create_engine, select, event
from sqlalchemy.orm import Session
from orkio_v2.models import BillingEntitlement, Membership, ThreadParticipant
from orkio_v2.services.dg08_marketplace_server import ProposalRequest, CatalogArtifact
from orkio_v2.runtime.mission_lab import Task, delegate
from test_dg08_marketplace_server_r04 import lab, check
from test_dg06_approval_lab_r05 import authority

@pytest.fixture
def r06(authority):
    from pg_queue import metadata, tenant_budget, mission, task, receipt, outbox
    from worker_r04 import SyntheticStore, extra, control, plan, reservation
    from marketplace_ledger_r06 import request_digest, preflight_ledger
    x=authority;c=x.lab.c;req=ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,4)
    intent=replace(x.intent,payload_sha256=request_digest(req))
    engine=create_engine('sqlite+pysqlite:///:memory:');metadata.create_all(engine);extra.create_all(engine)
    store=SyntheticStore(engine,sqlite_lab=True,clock=lambda:x.state.now)
    for t,b in [('tenant',10),('other',999)]:
        store.seed_tenant(t,b);store.seed_task(t,'mission','task',b,2,7)
    lease=store.claim("tenant","mission","w")
    assert lease.fence==intent.fence
    def run(**kw):
        with Session(x.lab.engine) as db:
            return preflight_ledger(**(dict(request=req,session=db,settings=x.args['settings'],ledger=x.ledger,intent=intent,store=store,catalog=x.lab.ports.catalog,review=x.lab.ports.review,plan_scopes={'lab':frozenset({'catalog.read'})},clock=lambda:x.state.now,lab_only=True)|kw))
    def approve():
        rid=x.ledger.request(intent);x.ledger.approve(rid,intent);return rid
    def snapshot():
        with engine.connect() as db: q={t.name:db.execute(select(t)).all() for t in (tenant_budget,mission,task,receipt,outbox,control,plan,reservation)}
        with sqlite3.connect(x.path) as db: a=db.execute('select * from approval order by id').fetchall()
        with Session(x.lab.engine) as db: e=[(v.id,v.status,v.plan_code) for v in db.scalars(select(BillingEntitlement)).all()]
        return q,a,e
    yield SimpleNamespace(x=x,req=req,intent=intent,run=run,approve=approve,snapshot=snapshot,store=store,engine=engine,lease=lease)
    engine.dispose()

def test_real_persisted_approval(r06):
    x=r06;check(x.run(),'IAM_GRANT_DENIED');rid=x.x.ledger.request(x.intent);check(x.run(),'IAM_GRANT_DENIED');x.x.ledger.approve(rid,x.intent)
    before=x.snapshot();result=x.run();check(result,'ELIGIBLE_PROPOSAL_ONLY');assert result.proposal.grant_ref==rid and x.snapshot()==before
    x.x.ledger.revoke(rid,x.intent);check(x.run(),'IAM_GRANT_DENIED')

def test_reopen_ledger(r06):
    from orkio_v2.services.dg06_approval_lab import ApprovalLedger
    rid=r06.approve(); other=ApprovalLedger(r06.x.path,**r06.x.args)
    assert r06.run(ledger=other).proposal.grant_ref==rid
    r06.x.ledger.revoke(rid,r06.intent);check(r06.run(ledger=other),'IAM_GRANT_DENIED')

@pytest.mark.parametrize('field,value',[('requested_units',5),('plugin_id','other'),('version','2.0.0'),('artifact_sha256','0'*64)])
def test_payload_pin(r06,field,value):
    r06.approve();check(r06.run(request=replace(r06.req,**{field:value})),'INTENT_PIN_MISMATCH')

@pytest.mark.parametrize('field,value',[('tenant_id','other'),('user_id','otheruser'),('thread_id','other'),('agent_id','other'),('task_id','other'),('mission_id','other'),('execution_id','other'),('correlation_id','other')])
def test_cross_binding(r06,field,value):
    r06.approve();i=replace(r06.intent,binding=replace(r06.intent.binding,**{field:value}));check(r06.run(intent=i),'IAM_GRANT_DENIED')

@pytest.mark.parametrize('mode',['member','approver','thread','agent','fence','expiry','subject','assignment','offline'])
def test_authority_lost(r06,mode):
    x=r06.x;r06.approve()
    with Session(x.lab.engine) as db:
        if mode in ('member','approver'):db.scalar(select(Membership).where(Membership.user_id==('user' if mode=='member' else 'approver'))).active=False
        if mode=='thread':db.scalar(select(ThreadParticipant)).active=False
        if mode=='agent':db.scalar(select(ThreadParticipant)).allowed_agent_ids=['other']
        db.commit()
    if mode=='fence':x.state.fence=2
    if mode=='expiry':x.state.now+=timedelta(minutes=5)
    if mode=='subject':x.state.a=replace(x.state.a,principal=replace(x.state.a.principal,external_subject='fake'))
    if mode=='assignment':x.state.a=replace(x.state.a,task=replace(x.state.a.task,task_id='other'))
    if mode=='offline':x.ledger.sessions=lambda:(_ for _ in ()).throw(RuntimeError('offline'))
    result=r06.run();assert result.proposal is None and result.execution_allowed is False

def test_quota_held(r06):
    r06.approve();r06.store.reserve(r06.lease);before=r06.snapshot();check(r06.run(),'QUOTA_INSUFFICIENT');assert r06.snapshot()==before

def test_other_tenant_held(r06):
    r06.approve();l=r06.store.claim('other','mission','w');r06.store.reserve(l);before=r06.snapshot();check(r06.run(),'ELIGIBLE_PROPOSAL_ONLY');assert r06.snapshot()==before

@pytest.mark.parametrize('mode',['kill','cancel'])
def test_quota_control(r06,mode):
    r06.approve();r06.store.kill('tenant') if mode=='kill' else r06.store.cancel('tenant','mission');check(r06.run(),'QUOTA_SNAPSHOT_REQUIRED')

def test_revoked_after_quota(r06,monkeypatch):
    rid=r06.approve();from marketplace_ledger_r06 import TenantQuotaReader
    old=TenantQuotaReader.read; calls=[]
    def read(self,b,now):
        val=old(self,b,now);calls.append(1)
        if len(calls)==1:r06.x.ledger.revoke(rid,r06.intent)
        return val
    monkeypatch.setattr(TenantQuotaReader,'read',read);check(r06.run(),'IAM_GRANT_CHANGED')

def test_quota_changed(r06,monkeypatch):
    r06.approve();from marketplace_ledger_r06 import TenantQuotaReader
    old=TenantQuotaReader.read;calls=[]
    def read(self,b,now):
        val=old(self,b,now);calls.append(1)
        if len(calls)==1:r06.store.reserve(r06.lease)
        return val
    monkeypatch.setattr(TenantQuotaReader,'read',read);check(r06.run(),'QUOTA_CHANGED')

def test_no_fallback(r06):
    check(r06.run(ledger=None),'IAM_LEDGER_UNAVAILABLE');check(r06.run(ledger=r06.x.lab.ports.grant),'IAM_LEDGER_UNAVAILABLE');check(r06.run(store=None),'QUOTA_PROVIDER_UNAVAILABLE');check(r06.run(lab_only=False),'DISABLED')

def test_no_writes_or_execution(r06):
    r06.approve();before=r06.snapshot();stm=[]
    def guard(c,cur,statement,*args):stm.append(statement.split()[0]);assert stm[-1]=='SELECT'
    for e in (r06.engine,r06.x.lab.engine):event.listen(e,'before_cursor_execute',guard)
    try:check(r06.run(),'ELIGIBLE_PROPOSAL_ONLY')
    finally:
        for e in (r06.engine,r06.x.lab.engine):event.remove(e,'before_cursor_execute',guard)
    assert stm and r06.snapshot()==before
    a=r06.x.lab.a; t=a.task; t2=Task('two','second','count');calls=[]
    with pytest.raises(PermissionError):delegate(a.turn,a.mission,(t,t2),(),{(t.agent_id,t.capability):lambda:calls.append(1),(t2.agent_id,t2.capability):lambda:calls.append(2)})
    assert not calls

@pytest.mark.parametrize('mode',['catalog','review','entitlement'])
def test_other_authority(r06,mode):
    r06.approve()
    if mode=='catalog':check(r06.run(catalog=lambda *_:(CatalogArtifact(r06.x.lab.c,b'tamper'),)),'CATALOG_PIN_MISMATCH')
    if mode=='review':check(r06.run(review=lambda b:replace(r06.x.lab.ports.review(b),tenant_id='other')),'REVIEW_SUBJECT_MISMATCH')
    if mode=='entitlement':
        with Session(r06.x.lab.engine) as db:db.get(BillingEntitlement,'tenante').status='cancelled';db.commit()
        check(r06.run(),'ENTITLEMENT_DENIED')


def test_dg07_expired_lease(r06):
    r06.approve();r06.x.state.now+=timedelta(seconds=31)
    # Extend unrelated billing/review TTL so the test reaches DG07.
    with Session(r06.x.lab.engine) as db:
        db.get(BillingEntitlement,'tenante').expires_at=r06.x.state.now+timedelta(seconds=20);db.commit()
    review=lambda b:replace(r06.x.lab.ports.review(b),expires_at=r06.x.state.now+timedelta(seconds=20))
    check(r06.run(review=review),'QUOTA_SNAPSHOT_REQUIRED')
    lease=r06.store.claim('tenant','mission','new');assert lease.fence>r06.intent.fence
    check(r06.run(review=review),'QUOTA_SNAPSHOT_REQUIRED')

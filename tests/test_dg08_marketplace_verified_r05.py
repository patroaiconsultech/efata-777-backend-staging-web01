from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from test_dg08_marketplace_server_r04 import lab, check
from orkio_v2.models import BillingEntitlement
from orkio_v2.services.dg08_marketplace_server import ProposalRequest, CatalogArtifact
from orkio_v2.services.dg08_marketplace_verified import VerifiedPorts, GrantEvidence, PURPOSE, preflight_verified
from orkio_v2.runtime.mission_lab import Task, delegate

class FixtureProvider:
    """Synthetic DG06 contract stand-in, NOT a real issuer."""
    def __init__(self,lab):self.lab=lab;self.calls=0;self.mutate=lambda x:x;self.valid=True;self.revoke_after=False
    def resolve(self,b):return self.mutate(GrantEvidence(self.lab.ports.grant(b),1,PURPOSE,'iam-evidence'))
    def verify_current(self,b,e):
        self.calls+=1
        return self.valid and not (self.revoke_after and self.calls>1)

@pytest.fixture
def verified(lab):
    from pg_queue import metadata, tenant_budget, mission, task, receipt, outbox
    from worker_r04 import SyntheticStore,extra,control,plan,reservation
    from dg08_quota_reader_r05 import R04QuotaReader
    qe=create_engine('sqlite+pysqlite:///:memory:');metadata.create_all(qe);extra.create_all(qe)
    store=SyntheticStore(qe,sqlite_lab=True,clock=lambda:lab.now)
    for t,b in [('tenant',10),('other',999)]:
        store.seed_tenant(t,b);store.seed_task(t,'mission','task',b,2,7)
    reader=R04QuotaReader(store);p=FixtureProvider(lab); calls=[]
    def quota(b,n):calls.append('quota');return reader(b,n)
    ports=VerifiedPorts(lab.ports.assignment,lab.ports.catalog,lab.ports.review,quota,p)
    def run(req=None,**kwargs):
        c=lab.c
        with Session(lab.engine) as db:
            return preflight_verified(req if req is not None else ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,4),**(dict(session=db,settings=SimpleNamespace(platform_owner_subject=''),ports=ports,plan_scopes={'lab':frozenset({'catalog.read','documents.read'})},clock=lambda:lab.now,enabled=True)|kwargs))
    def snapshot():
        with qe.connect() as db:return {t.name:db.execute(select(t)).all() for t in (tenant_budget,mission,task,receipt,outbox,control,plan,reservation)}
    yield SimpleNamespace(run=run,p=p,ports=ports,calls=calls,store=store,qe=qe,snapshot=snapshot)
    qe.dispose()

def test_positive_readonly(lab,verified):
    v=verified;before=v.snapshot();statements=[]
    def guard(c,cur,statement,*args):
        statements.append(statement.split()[0]);assert statements[-1]=='SELECT'
    for e in (v.qe,lab.engine):event.listen(e,'before_cursor_execute',guard)
    try:check(v.run(),'ELIGIBLE_PROPOSAL_ONLY');assert v.p.calls==2
    finally:
        for e in (v.qe,lab.engine):event.remove(e,'before_cursor_execute',guard)
    assert statements and v.snapshot()==before

def test_missing_provider(verified):
    check(verified.run(ports=replace(verified.ports,iam=None)),'IAM_PROVIDER_UNAVAILABLE');assert not verified.calls

def test_legacy_provider_rejected(lab,verified):
    check(verified.run(ports=replace(verified.ports,iam=lab.ports.grant)),'IAM_PROVIDER_UNAVAILABLE')

@pytest.mark.parametrize('kind',['schema','purpose','revision','boolrevision','ref','wrongtenant','owner','hash','revoked','expired','reviewid','raw'])
def test_invalid_grant(lab,verified,kind):
    def mutate(e):
        s=e.snapshot;b=s.binding
        return {'schema':lambda:replace(e,schema='v0'),'purpose':lambda:replace(e,purpose='execute'),'revision':lambda:replace(e,revision=0),'boolrevision':lambda:replace(e,revision=True),'ref':lambda:replace(e,evidence_ref=''),'wrongtenant':lambda:replace(e,snapshot=replace(s,binding=replace(b,tenant_id='other'))),'owner':lambda:replace(e,snapshot=replace(s,binding=replace(b,agent_id='other'))),'hash':lambda:replace(e,snapshot=replace(s,binding=replace(b,candidate=replace(b.candidate,artifact_sha256='0'*64)))),'revoked':lambda:replace(e,snapshot=replace(s,revoked=True)),'expired':lambda:replace(e,snapshot=replace(s,expires_at=lab.now)),'reviewid':lambda:replace(e,snapshot=replace(s,grant_id='review')),'raw':lambda:s}[kind]()
    verified.p.mutate=mutate;before=verified.snapshot();check(verified.run(),'IAM_GRANT_DENIED');assert not verified.calls and before==verified.snapshot()

def test_verifier_denies(verified):
    verified.p.valid=False;check(verified.run(),'IAM_GRANT_DENIED');assert not verified.calls

def test_revocation_after_quota(verified):
    verified.p.revoke_after=True;before=verified.snapshot();check(verified.run(),'IAM_GRANT_CHANGED');assert verified.calls==['quota'] and before==verified.snapshot()

def test_held_budget_and_cross_tenant(verified):
    s=verified.store;l=s.claim('tenant','mission','worker');s.reserve(l)
    before=verified.snapshot();check(verified.run(),'QUOTA_INSUFFICIENT');assert before==verified.snapshot()

def test_kill_switch(verified):
    verified.store.kill('tenant');before=verified.snapshot();check(verified.run(),'QUOTA_SNAPSHOT_REQUIRED');assert before==verified.snapshot()

def test_cancel(verified):
    verified.store.cancel('tenant','mission');check(verified.run(),'QUOTA_SNAPSHOT_REQUIRED')

def test_spoof_payload(verified):
    check(verified.run({'plugin_id':'sample.reader','entitlement':'premium','quota':999,'owner':'other','review':True,'grant':True}),'INVALID_REQUEST');assert not verified.calls

def test_entitlement_revoked(lab,verified):
    with Session(lab.engine) as db:db.get(BillingEntitlement,'tenante').status='cancelled';db.commit()
    check(verified.run(),'ENTITLEMENT_DENIED');assert not verified.calls

def test_catalog_hash(lab,verified):
    check(verified.run(ports=replace(verified.ports,catalog=lambda *_:(CatalogArtifact(lab.c,b'tampered'),))),'CATALOG_PIN_MISMATCH');assert not verified.calls

def test_review_spoof(lab,verified):
    check(verified.run(ports=replace(verified.ports,review=lambda b:replace(lab.ports.review(b),tenant_id='other'))),'REVIEW_SUBJECT_MISMATCH');assert not verified.calls

def test_owner_spoof(lab,verified):
    a=replace(lab.a,task=replace(lab.a.task,agent_id='other'))
    check(verified.run(ports=replace(verified.ports,assignment=lambda:a)),'ASSIGNMENT_DENIED');assert not verified.calls

def test_quota_wrong_binding(lab,verified):
    def q(b,n):return replace(verified.ports.quota(b,n),binding=replace(b,tenant_id='other'))
    check(verified.run(ports=replace(verified.ports,quota=q)),'QUOTA_SNAPSHOT_DENIED')

def test_dg02_no_execution(lab,verified):
    assert verified.run().proposal;calls=[];t=lab.a.task;t2=Task('two','second','count')
    with pytest.raises(PermissionError):delegate(lab.a.turn,lab.a.mission,(t,t2),(),{(t.agent_id,t.capability):lambda:calls.append(1),(t2.agent_id,t2.capability):lambda:calls.append(2)})
    assert not calls

@pytest.mark.parametrize('result',[False,1,'true',None])
def test_verifier_strict_boolean(verified,result):
    verified.p.verify_current=lambda *_:result
    check(verified.run(),'IAM_GRANT_DENIED');assert not verified.calls

def test_provider_exception(verified):
    def fail(_):raise RuntimeError('unavailable')
    verified.p.resolve=fail
    check(verified.run(),'SERVER_AUTHORITY_DENIED');assert not verified.calls

def test_other_tenant_hold_not_counted(verified):
    s=verified.store;l=s.claim('other','mission','worker');s.reserve(l)
    before=verified.snapshot();check(verified.run(),'ELIGIBLE_PROPOSAL_ONLY');assert before==verified.snapshot()

def test_other_mission_same_tenant_hold_counted(verified):
    s=verified.store;s.seed_task('tenant','second','task',10,2,7);l=s.claim('tenant','second','worker');s.reserve(l)
    before=verified.snapshot();check(verified.run(),'QUOTA_INSUFFICIENT');assert before==verified.snapshot()

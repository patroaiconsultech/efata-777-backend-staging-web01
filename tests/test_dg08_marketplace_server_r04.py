from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
import sys
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from orkio_v2.auth import Principal
from orkio_v2.database import Base
from orkio_v2.models import Tenant,User,Membership,BillingEntitlement
from orkio_v2.runtime.contracts import CanonicalTurnContext,RuntimeChannel,RuntimeRouteFamily
from orkio_v2.runtime.mission_lab import Mission,Task,delegate
from orkio_v2.services.dg08_marketplace_preflight import Candidate,ReviewRecord
from orkio_v2.services.dg08_marketplace_quota import GrantSnapshot
from orkio_v2.services.dg08_marketplace_server import (ProposalRequest,ServerAssignment,CatalogArtifact,ServerPorts,preflight_server)

ROOT=Path(__file__).resolve().parents[1]
@pytest.fixture
def lab(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT/'tools'/'efata_dg07_lab'))
    monkeypatch.syspath_prepend(str(ROOT/'tools'/'efata_dg08_lab'))
    from pg_queue import Queue,metadata,tenant_budget,mission,task,receipt,outbox
    from dg08_quota_reader import QuotaReader
    now=datetime(2026,11,27,tzinfo=timezone.utc); end=now+timedelta(seconds=20)
    engine=create_engine('sqlite+pysqlite:///:memory:'); Base.metadata.create_all(engine)
    with Session(engine) as db:
        for t,u in [('tenant','user'),('other','otheruser')]:
            db.add_all([Tenant(id=t,name=t),User(id=u,external_subject=u+'sub',email=u+'@example.test',display_name=u)])
        db.flush()
        for t,u in [('tenant','user'),('other','otheruser')]:
            db.add_all([Membership(tenant_id=t,user_id=u,role='admin',active=True),BillingEntitlement(id=t+'e',tenant_id=t,user_id=u,plan_code='lab',plan_name='Lab',status='active',starts_at=now-timedelta(days=1),expires_at=end)])
        db.commit()
    qe=create_engine('sqlite+pysqlite:///:memory:');metadata.create_all(qe); q=Queue(qe,sqlite_lab=True,clock=lambda:now,enforce_tenant_budget=True)
    for t,b in [('tenant',10),('other',999)]:
        q.configure_tenant(t,b);q.create_mission(t,'mission',b);q.submit(t,'mission','task')
    artifact=b'inert synthetic catalog record'; c=Candidate('sample.reader','1.2.3',sha256(artifact).hexdigest(),frozenset({'catalog.read'}))
    turn=CanonicalTurnContext('exec','req','thread','tenant','user','team','chair','chair','chair','Chair',None,RuntimeRouteFamily.TEAM,RuntimeChannel.CHAT_JSON,True,'lab',False,False,True)
    a=ServerAssignment(Principal('user','tenant',('admin',),external_subject='usersub'),turn,Mission('mission','tenant','user','thread','chair','exec','req'),Task('task','chair',c.plugin_id))
    calls=[]; reader=QuotaReader(q)
    def quota(b,n): calls.append('quota');return reader(b,n)
    def review(b):return ReviewRecord(b.tenant_id,b.user_id,b.candidate,'review',end)
    def grant(b):return GrantSnapshot(b,'grant',True,False,end,now)
    ports=ServerPorts(lambda:a,lambda *_:(CatalogArtifact(c,artifact),),review,grant,quota)
    def snapshot():
        with qe.connect() as conn:return {table.name:conn.execute(select(table)).all() for table in (tenant_budget,mission,task,receipt,outbox)}
    def run(req=None,**kwargs):
        with Session(engine) as db:
            return preflight_server(req if req is not None else ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,4),**dict(session=db,settings=SimpleNamespace(platform_owner_subject=''),ports=ports,plan_scopes={'lab':frozenset({'catalog.read','documents.read'})},clock=lambda:now,enabled=True)|kwargs)
    yield SimpleNamespace(now=now,end=end,c=c,a=a,ports=ports,calls=calls,run=run,engine=engine,q=q,qe=qe,snapshot=snapshot,artifact=artifact)
    qe.dispose();engine.dispose()

def check(result,reason):
    assert result.reason==reason
    assert result.execution_allowed is result.charge_allowed is result.reservation_allowed is False
    assert bool(result.proposal)==(reason=='ELIGIBLE_PROPOSAL_ONLY')

def test_positive_and_no_write(lab):
    before=lab.snapshot(); r=lab.run();check(r,'ELIGIBLE_PROPOSAL_ONLY');assert r.proposal.expires_at==lab.now+timedelta(seconds=10)
    assert lab.run()==r and lab.snapshot()==before
    assert not before['dg07_receipt']

def test_missing_ports(lab):check(lab.run(ports=ServerPorts()),'SERVER_AUTHORITY_UNAVAILABLE')
def test_disabled(lab):check(lab.run(enabled=False),'DISABLED')
@pytest.mark.parametrize('req',[{'plugin_id':'sample.reader','grant':True},ProposalRequest('sample.reader','1.2.3','a'*64,True),ProposalRequest('sample.reader','1.2.3','a'*64,-1)])
def test_untrusted_request(lab,req):check(lab.run(req),'INVALID_REQUEST');assert not lab.calls
@pytest.mark.parametrize('field,value',[('tenant_id','other'),('user_id','otheruser'),('external_subject','forged')])
def test_identity_denial(lab,field,value):
    a=replace(lab.a,principal=replace(lab.a.principal,**{field:value}));r=lab.run(ports=replace(lab.ports,assignment=lambda:a));check(r,'SERVER_AUTHORITY_DENIED' if field=='external_subject' else 'ASSIGNMENT_DENIED');assert not lab.calls
@pytest.mark.parametrize('kind',['membership','expired','cancelled','scope','missing'])
def test_entitlement_or_membership(lab,kind):
    with Session(lab.engine) as db:
        e=db.get(BillingEntitlement,'tenante')
        if kind=='membership':db.scalar(select(Membership).where(Membership.tenant_id=='tenant')).active=False
        elif kind=='expired':e.expires_at=lab.now
        elif kind=='cancelled':e.status='cancelled'
        elif kind=='scope':e.plan_code='unknown'
        else:db.delete(e)
        db.commit()
    check(lab.run(),{'membership':'SERVER_AUTHORITY_DENIED','scope':'ENTITLEMENT_SCOPE_DENIED'}.get(kind,'ENTITLEMENT_DENIED'));assert not lab.calls
@pytest.mark.parametrize('kind',['bytes','version','digest','duplicate'])
def test_catalog_pinning(lab,kind):
    c=lab.c; req=ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,4); entry=CatalogArtifact(c,lab.artifact)
    if kind=='bytes':entry=replace(entry,artifact=b'changed')
    elif kind=='version':req=replace(req,version='2.0.0')
    elif kind=='digest':req=replace(req,artifact_sha256='a'*64)
    check(lab.run(req,ports=replace(lab.ports,catalog=lambda *_:(entry,entry) if kind=='duplicate' else (entry,))),'CATALOG_PIN_MISMATCH');assert not lab.calls
@pytest.mark.parametrize('kind',['missing','revoked','wrongtenant','reviewid','expired'])
def test_grant(lab,kind):
    def grant(b):
        g=lab.ports.grant(b)
        return {'missing':lambda:None,'revoked':lambda:replace(g,revoked=True),'wrongtenant':lambda:replace(g,binding=replace(b,tenant_id='other')),'reviewid':lambda:replace(g,grant_id='review'),'expired':lambda:replace(g,expires_at=lab.now)}[kind]()
    before=lab.snapshot();check(lab.run(ports=replace(lab.ports,grant=grant)),'IAM_GRANT_DENIED');assert not lab.calls and lab.snapshot()==before

def test_review_not_grant(lab):check(lab.run(ports=replace(lab.ports,review=lambda _:None)),'REVIEW_RECORD_REQUIRED');assert not lab.calls

def test_acl_closed(lab):
    c=replace(lab.c,scopes=frozenset({'documents.read'}));check(lab.run(ports=replace(lab.ports,catalog=lambda *_:(CatalogArtifact(c,lab.artifact),))),'SEC_P0_001_DOCUMENT_SCOPE_BLOCKED');assert not lab.calls

def test_quota_insufficient_even_other_tenant_has_budget(lab):
    before=lab.snapshot();c=lab.c;check(lab.run(ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,11)),'QUOTA_INSUFFICIENT');assert before==lab.snapshot()

def test_actual_dg07_spend_and_revocation(lab):
    l=lab.q.claim('tenant','mission','worker');assert lab.q.complete(l,1,8,yield_after=True)
    before=lab.snapshot();check(lab.run(),'QUOTA_INSUFFICIENT');assert before==lab.snapshot()
    lab.q.revoke('tenant','mission');before=lab.snapshot();check(lab.run(),'QUOTA_SNAPSHOT_REQUIRED');assert before==lab.snapshot()

def test_dg02_no_approval(lab):
    p=lab.run().proposal;assert p is not None; calls=[];t=lab.a.task;t2=Task('two','second','count')
    with pytest.raises(PermissionError):delegate(lab.a.turn,lab.a.mission,(t,t2),(),{(t.agent_id,t.capability):lambda:calls.append(1),(t2.agent_id,t2.capability):lambda:calls.append(2)})
    assert not calls

def test_entitlement_expiry_caps_proposal(lab):
    with Session(lab.engine) as db:db.get(BillingEntitlement,'tenante').expires_at=lab.now+timedelta(seconds=2);db.commit()
    r=lab.run();check(r,'ELIGIBLE_PROPOSAL_ONLY');assert r.proposal.expires_at==lab.now+timedelta(seconds=2)

def test_slow_resolution(lab):
    times=iter([lab.now,lab.now+timedelta(seconds=11)]);check(lab.run(clock=lambda:next(times)),'SERVER_FACTS_EXPIRED')

def test_no_dml_in_either_database(lab):
    from sqlalchemy import event
    statements=[]
    def guard(conn,cursor,statement,parameters,context,executemany):
        statements.append(statement.strip().split()[0].upper())
        assert statements[-1]=='SELECT'
    for engine in (lab.engine,lab.qe):event.listen(engine,'before_cursor_execute',guard)
    try:
        check(lab.run(),'ELIGIBLE_PROPOSAL_ONLY')
        check(lab.run(ports=replace(lab.ports,grant=lambda _:None)),'IAM_GRANT_DENIED')
    finally:
        for engine in (lab.engine,lab.qe):event.remove(engine,'before_cursor_execute',guard)
    assert statements and all(s=='SELECT' for s in statements)

def test_invalid_review_never_calls_grant_or_quota(lab):
    calls=[]
    check(lab.run(ports=replace(lab.ports,review=lambda _:None,grant=lambda _:calls.append('grant'))),'REVIEW_RECORD_REQUIRED')
    assert not calls and not lab.calls

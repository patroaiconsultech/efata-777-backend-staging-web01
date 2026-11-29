from dataclasses import replace
from types import SimpleNamespace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified
from test_dg06_approval_lab_r05 import authority
from test_dg06_verified_approval_r06 import native
from test_dg02_mission_store_r06 import Fixtures
from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_intent_draft import SessionBinding
from orkio_v2.services.dg06_verified_approval_r06 import marketplace_intent, NativeApprovalLedger
from orkio_v2.services.dg08_marketplace_server import ServerAssignment
from orkio_v2.models import NativeSession, BillingEntitlement


@pytest.fixture
def gate(native,tmp_path):
    from marketplace_gate_r07 import ProposalJournal, check_marketplace
    from worker_r04 import SyntheticStore, extra
    from pg_queue import metadata
    n=native; a=n.x.state.a
    f=Fixtures();f.binding=SessionBinding('tenant','user','thread','session')
    f.context=replace(a.turn,internal_persistence_allowed=True)
    original_resolve=f.resolve; f.resolve=lambda actor,turn_id:replace(original_resolve(actor,turn_id),source="text")
    f.plan=(Assignment('chair',n.r.plugin_id),Assignment('other-agent','queue.preview'))
    # Jarvis test uses wall clock for consent; IAM/queue use fixed lab clock.
    g=JarvisGatewayLab(sessions=f,authority=f)
    jid=g.start(request=f.request,turn_id='turn')['journey_id'];g.confirm(request=f.request,journey_id=jid)
    ms=MissionStore(tmp_path/'mission.db',gateway=g,authority=f)
    item=ms.admit(f.request,jid)[0]
    n.x.state.a=ServerAssignment(a.principal,f.context,item.mission,item.task)
    b=replace(n.i.binding,mission_id=item.mission.mission_id,task_id=item.task.task_id)
    intent=marketplace_intent(b,n.r,1)
    qe=create_engine('sqlite+pysqlite:///:memory:');metadata.create_all(qe);extra.create_all(qe)
    q=SyntheticStore(qe,sqlite_lab=True,clock=lambda:n.x.state.now)
    for tenant,budget in [('tenant',10),('other',999)]:
        q.seed_tenant(tenant,budget);q.seed_task(tenant,b.mission_id,b.task_id,budget,2,7)
    lease=q.claim('tenant',b.mission_id,'worker')
    journal=ProposalJournal(tmp_path/'proposals.sqlite3',lab_only=True)
    def run(**kw):
        return check_marketplace(**(dict(request=n.r,mission_store=ms,authenticated_request=f.request,journey_id=jid,ledger=n.l,intent=intent,queue=q,journal=journal,catalog=n.x.lab.ports.catalog,review=n.x.lab.ports.review,plan_scopes={'lab':frozenset({'catalog.read'})},clock=lambda:n.x.state.now,lab_only=True)|kw))
    def issue():
        rid=n.l.request(intent);n.l.approve(rid,intent);return rid
    def count():
        with sqlite3.connect(journal.path) as db:return db.execute('select count(*) from dg08_proposal').fetchone()[0]
    yield SimpleNamespace(n=n,f=f,ms=ms,jid=jid,q=q,qe=qe,lease=lease,j=journal,i=intent,run=run,issue=issue,count=count,item=item)
    qe.dispose()


def assert_gate(r,reason,eligible=False):
    assert r.decision.reason==reason
    assert r.proposal_only is True
    assert not any([r.execution_allowed,r.reservation_allowed,r.charge_allowed,r.installation_allowed])
    assert bool(r.receipt_id)==bool(r.decision.proposal)==eligible


def test_native_mission_quota_and_replay(gate):
    from marketplace_gate_r07 import ProposalJournal
    assert_gate(gate.run(),'IAM_GRANT_DENIED');assert gate.count()==0
    rid=gate.issue();r=gate.run();assert_gate(r,'ELIGIBLE_PROPOSAL_ONLY',True)
    assert r.decision.proposal.grant_ref==rid and r.decision.proposal.binding.task_id==gate.item.task.task_id
    assert_gate(gate.run(journal=ProposalJournal(gate.j.path,lab_only=True)),'REPLAY_DENIED');assert gate.count()==1


def test_quota_and_other_tenant(gate):
    gate.issue();other=gate.q.claim('other',gate.i.binding.mission_id,'worker');gate.q.reserve(other)
    gate.q.reserve(gate.lease);assert_gate(gate.run(),'QUOTA_INSUFFICIENT');assert gate.count()==0


def test_other_tenant_reservation_does_not_reduce_own_quota(gate):
    gate.issue();other=gate.q.claim('other',gate.i.binding.mission_id,'worker');gate.q.reserve(other)
    assert_gate(gate.run(),'ELIGIBLE_PROPOSAL_ONLY',True)

@pytest.mark.parametrize('mode',['revoked','logout','expired','cancel','kill','lease','spoof','cross','legacy','no_ledger','disabled'])
def test_negative(gate,mode):
    n=gate.n;rid=gate.issue();kw={}
    if mode=='revoked':n.l.revoke(rid,gate.i)
    if mode=='logout':
        with Session(n.x.lab.engine) as db:db.get(NativeSession,n.s.hum_id).revoked_at=n.x.state.now;db.commit()
    if mode=='expired':n.x.state.now+=timedelta(minutes=6)
    if mode=='cancel':gate.ms.cancel(gate.f.request,gate.jid)
    if mode=='kill':gate.q.kill('tenant')
    if mode=='lease':n.x.state.now+=timedelta(seconds=31)
    if mode=='spoof':kw['request']=replace(n.r,requested_units=5)
    if mode=='cross':kw['intent']=replace(gate.i,binding=replace(gate.i.binding,tenant_id='other'))
    if mode=='legacy':kw['ledger']=n.x.ledger
    if mode=='no_ledger':kw['ledger']=None
    if mode=='disabled':kw['lab_only']=False
    result=gate.run(**kw);assert result.proposal_only and not result.receipt_id and not result.decision.proposal and not result.execution_allowed;assert gate.count()==0

@pytest.mark.parametrize('change',['quota','revocation','mission'])
def test_change_during_preflight(gate,monkeypatch,change):
    from marketplace_ledger_r06 import TenantQuotaReader
    rid=gate.issue();original=TenantQuotaReader.read;calls=[]
    def read(self,b,now):
        result=original(self,b,now);calls.append(1)
        if len(calls)==1:
            if change=='quota':gate.q.reserve(gate.lease)
            if change=='revocation':gate.n.l.revoke(rid,gate.i)
            if change=='mission':gate.ms.cancel(gate.f.request,gate.jid)
        return result
    monkeypatch.setattr(TenantQuotaReader,'read',read)
    r=gate.run();assert not r.receipt_id and not r.execution_allowed and gate.count()==0 and calls


def test_concurrent_replay(gate,tmp_path):
    # Clone only synthetic DBs to file-backed engines for independent connections.
    n=gate.n
    def clone(engine,name):
        path=tmp_path/name
        with engine.connect() as conn, sqlite3.connect(path) as target:
            conn.connection.driver_connection.backup(target)
        return create_engine('sqlite+pysqlite:///'+str(path))
    gate.issue();iam=clone(n.x.lab.engine,'iam.db');qe=clone(gate.qe,'queue.db')
    from worker_r04 import SyntheticStore
    q=SyntheticStore(qe,sqlite_lab=True,clock=lambda:n.x.state.now)
    ledger=NativeApprovalLedger(n.l.path,**(n.args|dict(session_factory=lambda:Session(iam))))
    try:
        with ThreadPoolExecutor(4) as pool:
            rs=list(pool.map(lambda _:gate.run(ledger=ledger,queue=q),range(8)))
        assert sorted(r.decision.reason for r in rs)==['ELIGIBLE_PROPOSAL_ONLY']+['REPLAY_DENIED']*7
        assert sum(bool(r.receipt_id) for r in rs)==gate.count()==1
        assert all(not r.execution_allowed for r in rs)
    finally:iam.dispose();qe.dispose()


def test_actual_dg07_native_type_mismatch(gate):
    from consumer_r06 import DurableConsumer
    with pytest.raises(PermissionError,match='TRUSTED_LAB_COMPOSITION_REQUIRED'):
        DurableConsumer(gate.q,gate.n.l,gate.i,lab_only=True)


def test_expired_lease_with_live_entitlement(gate):
    gate.issue();n=gate.n;n.x.state.now+=timedelta(seconds=31)
    with Session(n.x.lab.engine) as db:
        db.get(BillingEntitlement,'tenante').expires_at=n.x.state.now+timedelta(seconds=20);db.commit()
    review=lambda b:replace(n.x.lab.ports.review(b),expires_at=n.x.state.now+timedelta(seconds=20))
    assert_gate(gate.run(review=review),'QUOTA_SNAPSHOT_REQUIRED');assert gate.count()==0


def test_reissued_grant_cannot_replay_same_intent(gate):
    rid=gate.issue();assert_gate(gate.run(),'ELIGIBLE_PROPOSAL_ONLY',True)
    gate.n.l.revoke(rid,gate.i);assert gate.issue()!=rid
    assert_gate(gate.run(),'REPLAY_DENIED');assert gate.count()==1


def test_no_billing_queue_or_approval_mutations(gate):
    from sqlalchemy import event
    from pg_queue import metadata
    from worker_r04 import extra
    gate.issue()
    def snapshot():
        with gate.qe.connect() as db:
            q={t.name:db.execute(select(t)).all() for t in list(metadata.tables.values())+list(extra.tables.values())}
        with sqlite3.connect(gate.n.l.path) as db:
            a=[db.execute('SELECT * FROM '+t+' ORDER BY rowid').fetchall() for t in ('approval','native_proof','approval_event')]
        return q,a
    before=snapshot();statements=[]
    def guard(conn,cursor,statement,*args):
        statements.append(statement.split()[0]);assert statements[-1]=='SELECT'
    for e in (gate.qe,gate.n.x.lab.engine):event.listen(e,'before_cursor_execute',guard)
    try:assert_gate(gate.run(),'ELIGIBLE_PROPOSAL_ONLY',True)
    finally:
        for e in (gate.qe,gate.n.x.lab.engine):event.remove(e,'before_cursor_execute',guard)
    assert statements and snapshot()==before and gate.count()==1

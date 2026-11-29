"""DG07 R07 V2: real R06 producer/consumer code, synthetic authority fixtures only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import multiprocessing
import os
from types import SimpleNamespace
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.dg06_approval_lab import Intent
from orkio_v2.services.dg06_verified_approval_r06 import NativeApprovalLedger
from orkio_v2.services.dg08_marketplace_preflight import Candidate
from orkio_v2.services.dg08_marketplace_quota import Binding
from test_dg02_mission_store_r06 import Fixtures
from efata_dg03_lab.factory import CAPABILITY
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified


def engine(path):
    e=create_engine('sqlite:///'+str(path),connect_args={'timeout':15})
    @event.listens_for(e,'connect')
    def setup(c,r):
        c.isolation_level=None; c.execute('PRAGMA foreign_keys=ON')
    @event.listens_for(e,'begin')
    def begin(c): c.exec_driver_sql('BEGIN IMMEDIATE')
    return e


@pytest.fixture
def composed(native,tmp_path):
    from pg_queue import metadata, task, receipt, outbox, tenant_budget
    from worker_r04 import SyntheticStore, extra, reservation
    from authorized_worker_r07 import AuthorizedWorker
    n=native
    # Move the real, synthetic native-session fixture into a file DB so distinct
    # threads and a restarted worker use fresh connections (no real credentials).
    iam_path=tmp_path/'iam.db'; ie=create_engine('sqlite:///'+str(iam_path))
    with n.x.lab.engine.connect() as src, ie.connect() as dst:
        src.connection.driver_connection.backup(dst.connection.driver_connection)
    ie.dispose()
    a=Fixtures(); a.binding=replace(a.binding,user_id='user',session_id=n.s.req_id)
    a.context=replace(a.context,user_id='user',request_id='req')
    a.plan=(Assignment('chair','catalog.read'),Assignment('factory',CAPABILITY))
    gateway=JarvisGatewayLab(sessions=a,authority=a)
    jid=gateway.start(request=a.request,turn_id='turn')['journey_id']
    gateway.confirm(request=a.request,journey_id=jid)
    mp=tmp_path/'mission.db'; qp=tmp_path/'queue.db'
    ms=MissionStore(mp,gateway=gateway,authority=a); item,other=ms.admit(a.request,jid)
    m,t=item.mission,item.task
    # Explicit lab-only assignment adapter; never infer production permission
    # from the Jarvis proposal. Native ledger independently checks IAM/session/MFA.
    n.x.state.a=replace(n.x.state.a,mission=m,task=t,turn=replace(a.context,execution_allowed=True))
    c=Candidate('catalog.read','1.0.0',sha256(b'inert').hexdigest(),frozenset({'catalog.read'}))
    b=Binding(m.tenant_id,m.user_id,m.thread_id,m.execution_id,m.correlation_id,m.mission_id,t.task_id,t.agent_id,c)
    intent=Intent(b,'execution',item.payload_sha256,1)
    q=engine(qp);metadata.create_all(q);extra.create_all(q)
    store=SyntheticStore(q,sqlite_lab=True,clock=lambda:n.x.state.now)
    store.seed_tenant(m.tenant_id,0)
    for wi in (item,other):store.seed_task(m.tenant_id,m.mission_id,wi.task.task_id,0,1,0)
    q.dispose()
    opened=[]
    def reopen():
        ie=create_engine('sqlite:///'+str(iam_path));qe=engine(qp);opened.extend([ie,qe])
        ledger=NativeApprovalLedger(n.l.path,**(n.args|{'session_factory':lambda:Session(ie)}))
        store=SyntheticStore(qe,sqlite_lab=True,clock=lambda:n.x.state.now)
        ms=MissionStore(mp,gateway=gateway,authority=a)
        return SimpleNamespace(ledger=ledger,store=store,ms=ms,worker=AuthorizedWorker(missions=ms,approvals=ledger,queue=store,request=a.request,journey_id=jid,lab_only=True))
    def approve(i):
        n.x.state.fence=i.fence
        ledger=reopen().ledger; rid=ledger.request(i); proof=ledger.approve(rid,i)
        assert proof.execution_allowed is False
        return rid
    def snapshot():
        qe=engine(qp)
        try:
            with qe.connect() as db:
                return {tab.name:[dict(r) for r in db.execute(select(tab)).mappings()] for tab in (task,receipt,outbox,tenant_budget,reservation)}
        finally:qe.dispose()
    yield SimpleNamespace(n=n,a=a,jid=jid,item=item,other=other,intent=intent,reopen=reopen,approve=approve,snapshot=snapshot)
    for e in opened:e.dispose()


def test_approval_missing_denies_before_claim(composed):
    x=composed; before=x.snapshot()
    with pytest.raises(PermissionError,match='CURRENT_APPROVAL_REQUIRED'):x.reopen().worker.run_once(x.intent,'w')
    assert x.snapshot()==before


def test_exact_task_approved_once_receipt_outbox(composed):
    x=composed; rid=x.approve(x.intent); p=x.reopen()
    r=p.worker.run_once(x.intent,'w')
    assert r.approval_ref==rid and r.fence==1 and r.status=='SYNTHETIC_COMPLETED' and not r.execution_allowed
    state=x.snapshot();rows=state['dg07_task'];assert {r['task']:r['state'] for r in rows}=={x.item.task.task_id:'done',x.other.task.task_id:'queued'}
    assert len(state['dg07_receipt'])==1 and state['dg07_tenant_budget'][0]['spent']==0
    completed=[v for v in state['dg07_outbox'] if v['kind']=='WorkCompleted']; assert len(completed)==1
    payload=json.loads(completed[0]['payload']); assert payload['lab_authorization']=={'approval_ref':rid,'intent_sha256':r.intent_sha256,'payload_sha256':x.intent.payload_sha256}
    assert payload['fence']==1 and payload['execution_allowed'] is False
    with pytest.raises(PermissionError,match='DUPLICATE_OR_UNAVAILABLE'):x.reopen().worker.run_once(x.intent,'w2')
    assert x.snapshot()==state


def test_competing_workers(composed):
    x=composed;x.approve(x.intent)
    def run(w):
        try:return x.reopen().worker.run_once(x.intent,w).status
        except PermissionError:return 'DENIED'
    with ThreadPoolExecutor(4) as p: results=list(p.map(run,['a','b','c','d']))
    assert results.count('SYNTHETIC_COMPLETED')==1 and results.count('DENIED')==3
    assert len(x.snapshot()['dg07_receipt'])==1


@pytest.mark.parametrize('mode',['wrong_tenant','payload','task','fence','revoked','expired','cancelled','untrusted_intent'])
def test_invalid_authorization_no_mutation(composed,mode):
    x=composed;rid=x.approve(x.intent);p=x.reopen();i=x.intent
    if mode=='wrong_tenant':i=replace(i,binding=replace(i.binding,tenant_id='other'))
    if mode=='payload':i=replace(i,payload_sha256='a'*64)
    if mode=='task':i=replace(i,binding=replace(i.binding,task_id=x.other.task.task_id))
    if mode=='fence':i=replace(i,fence=2)
    if mode=='revoked':p.ledger.revoke(rid,i)
    if mode=='expired':x.n.x.state.now+=timedelta(minutes=5)
    if mode=='cancelled':p.ms.cancel(x.a.request,x.jid)
    if mode=='untrusted_intent':i={'approved':True}
    before=x.snapshot()
    with pytest.raises(PermissionError,match='CURRENT_APPROVAL_REQUIRED'):p.worker.run_once(i,'w')
    assert x.snapshot()==before


def test_revocation_after_reservation_denies_settlement(composed):
    x=composed;rid=x.approve(x.intent);p=x.reopen();l=p.worker.claim(x.intent,'w');p.worker.reserve(x.intent,l)
    p.ledger.revoke(rid,x.intent);before=x.snapshot()
    with pytest.raises(PermissionError):p.worker.complete(x.intent,l)
    assert x.snapshot()==before and not before['dg07_receipt']


def test_queue_cancel_after_reservation(composed):
    x=composed;x.approve(x.intent);p=x.reopen();l=p.worker.claim(x.intent,'w');p.worker.reserve(x.intent,l)
    p.store.cancel(l.tenant,l.mission);before=x.snapshot()
    with pytest.raises(ValueError):p.worker.complete(x.intent,l)
    assert x.snapshot()==before and not before['dg07_receipt']
    assert before['dg07_r04_reservation'][0]['state']=='released'


@pytest.mark.skipif('fork' not in multiprocessing.get_all_start_methods(),reason='POSIX worker crash test')
def test_actual_worker_crash_recover_new_fence(composed):
    x=composed;x.approve(x.intent)
    # Parent retains synthetic Jarvis authority in memory; child opens new DB
    # connections. This proves worker-process recovery, not a cold API restart.
    def crash():
        p=x.reopen();l=p.worker.claim(x.intent,'crash',ttl=1);p.worker.reserve(x.intent,l);os._exit(73)
    child=multiprocessing.get_context('fork').Process(target=crash);child.start();child.join(20)
    if child.is_alive():child.kill();child.join();pytest.fail('worker timeout')
    assert child.exitcode==73
    before=x.snapshot();assert not before['dg07_receipt'] and before['dg07_r04_reservation'][0]['state']=='held'
    x.n.x.state.now+=timedelta(seconds=2)
    p=x.reopen()
    with pytest.raises(PermissionError,match='DUPLICATE_OR_UNAVAILABLE'):p.worker.run_once(x.intent,'no-new-fence')
    assert x.snapshot()==before
    i=replace(x.intent,fence=2)
    with pytest.raises(PermissionError,match='CURRENT_APPROVAL_REQUIRED'):p.worker.run_once(i,'no-approval')
    x.approve(i); r=x.reopen().worker.run_once(i,'restarted')
    assert r.fence==2
    s=x.snapshot();assert len(s['dg07_receipt'])==1
    assert sorted(v['state'] for v in s['dg07_r04_reservation'])==['released','settled']
    assert sum(v['kind']=='WorkCompleted' for v in s['dg07_outbox'])==1


def test_first_mismatch_real_factory_not_authorized(composed):
    # R06's DG06 gate supports only catalog.read and owner-agent assignment.
    # Never fabricate a broader approval for the actual factory task.
    x=composed; t=x.other.task; i=replace(x.intent,payload_sha256=x.other.payload_sha256,binding=replace(x.intent.binding,task_id=t.task_id,agent_id=t.agent_id,candidate=replace(x.intent.binding.candidate,plugin_id=t.capability)))
    before=x.snapshot();p=x.reopen()
    # The actual DG06 ledger itself denies a delegated factory assignment.
    with pytest.raises(PermissionError,match='ASSIGNMENT_DENIED'):p.ledger.request(i)
    with pytest.raises(PermissionError,match='CURRENT_APPROVAL_REQUIRED'):p.worker.run_once(i,'factory')
    assert x.snapshot()==before


def test_same_lease_concurrent_completion_rejected(composed):
    x=composed;x.approve(x.intent);p=x.reopen();l=p.worker.claim(x.intent,'w');p.worker.reserve(x.intent,l)
    def run(_):
        try:return x.reopen().worker.complete(x.intent,l).status
        except (PermissionError,ValueError):return 'DENIED'
    with ThreadPoolExecutor(3) as pool: results=list(pool.map(run,range(3)))
    assert results.count('SYNTHETIC_COMPLETED')==1 and results.count('DENIED')==2
    assert len(x.snapshot()['dg07_receipt'])==1

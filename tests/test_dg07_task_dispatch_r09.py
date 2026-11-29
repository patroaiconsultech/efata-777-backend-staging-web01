"""R08 native producer and persisted DG02 consumer: no forged execution grant."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import sqlite3
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from sqlalchemy import update
from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore, MissionAccess, VerifiedDispatchApproval
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.dg06_approval_lab import Intent
from test_dg02_mission_store_r06 import Fixtures
from test_dg07_authorized_worker_r07_v2 import composed
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified
from task_dispatch_r09 import TASK_APP, DispatchBlocked, prepare_task_app, read_inert_receipt
from pg_queue import outbox


class RecoveryPort:
    def __init__(self, a, candidate):
        self.a=a; self.mid=candidate.mission.mission_id
        self.access=MissionAccess(replace(a.context,execution_allowed=True),candidate.intent.content_digest,candidate.consent_evidence_id)
        self.grant_calls=0
    def current_access(self, request, mission_id):
        return self.access if request is self.a.request and mission_id==self.mid else None
    def verified_approval(self,item):
        # Deliberately tempting projection; must NEVER be reached before native DG06.
        self.grant_calls+=1
        return VerifiedDispatchApproval('not-native',item.payload_sha256,'human',datetime.now(timezone.utc)+timedelta(minutes=1),True)


@pytest.fixture
def app_request(composed,tmp_path):
    x=composed; a=Fixtures(); a.binding=replace(a.binding,user_id='user',session_id=x.n.s.req_id)
    a.context=replace(a.context,user_id='user',request_id='req')
    a.plan=(Assignment('chair','catalog.read'),Assignment('factory',TASK_APP))
    g=JarvisGatewayLab(sessions=a,authority=a)
    jid=g.start(request=a.request,turn_id='turn')['journey_id'];g.confirm(request=a.request,journey_id=jid)
    c=g.confirmed_candidate(request=a.request,journey_id=jid)
    port=RecoveryPort(a,c);path=tmp_path/'app_mission.sqlite'
    ms=MissionStore(path,gateway=g,authority=a,dispatch_authority=port)
    _, item=ms.admit(a.request,jid)
    p=x.reopen(); m,t=item.mission,item.task
    b=replace(x.intent.binding,tenant_id=m.tenant_id,user_id=m.user_id,thread_id=m.thread_id,execution_id=m.execution_id,
              correlation_id=m.correlation_id,mission_id=m.mission_id,task_id=t.task_id,agent_id=t.agent_id,
              candidate=replace(x.intent.binding.candidate,plugin_id=TASK_APP,scopes=frozenset({'sandbox.generate'})))
    return x,a,g,jid,port,ms,item,p,Intent(b,'execution',item.payload_sha256,1)


def test_actual_task_app_denied_before_dispatch_claim(app_request):
    x,a,g,jid,port,ms,i,p,intent=app_request
    before=x.snapshot()
    # Direct native producer must reject exact new capability (not only adapter).
    with pytest.raises(PermissionError): p.ledger.request(intent)
    assert p.ledger.execution_approval(intent) is None
    with pytest.raises(DispatchBlocked,match='DG06_SCOPE_DENIED'):
        prepare_task_app(missions=ms,approvals=p.ledger,request=a.request,mission_id=i.mission.mission_id,task_id=i.task.task_id,intent=intent)
    assert port.grant_calls==0 and x.snapshot()==before
    with sqlite3.connect(ms.path) as db: assert db.execute('SELECT count(*) FROM dispatch_receipt').fetchone()==(0,)


@pytest.mark.parametrize('mutation',['tenant','payload','task','catalog','dict','foreign_request','wrong_capability','cancelled'])
def test_no_bypass_or_mutation(app_request,mutation):
    x,a,g,jid,port,ms,i,p,intent=app_request; request=a.request; tid=i.task.task_id
    if mutation=='tenant':intent=replace(intent,binding=replace(intent.binding,tenant_id='other'))
    if mutation=='payload':intent=replace(intent,payload_sha256='a'*64)
    if mutation=='task':intent=replace(intent,binding=replace(intent.binding,task_id='other'))
    if mutation=='catalog':intent=replace(intent,binding=replace(intent.binding,candidate=replace(intent.binding.candidate,plugin_id='catalog.read',scopes=frozenset({'catalog.read'}))))
    if mutation=='dict':intent={'execution_allowed':True}
    if mutation=='foreign_request':request={'tenant_id':i.mission.tenant_id}
    if mutation=='wrong_capability':tid=ms.recover(request,i.mission.mission_id)[0].task.task_id
    if mutation=='cancelled':ms.cancel(a.request,jid)
    before=x.snapshot()
    with pytest.raises(DispatchBlocked):
        prepare_task_app(missions=ms,approvals=p.ledger,request=request,mission_id=i.mission.mission_id,task_id=tid,intent=intent)
    assert port.grant_calls==0 and x.snapshot()==before


def recovered(x,p):
    c=p.ms.gateway.confirmed_candidate(request=x.a.request,journey_id=x.jid)
    return MissionStore(p.ms.path,gateway=None,authority=x.a,dispatch_authority=RecoveryPort(x.a,c))


def read(x,p,ms,task=None,request=None):
    return read_inert_receipt(missions=ms,queue=p.store,request=x.a.request if request is None else request,
        mission_id=x.item.mission.mission_id,task_id=x.item.task.task_id if task is None else task)


def test_reopened_receipt_is_real_inert_not_app(composed):
    x=composed; rid=x.approve(x.intent); p=x.reopen(); result=p.worker.run_once(x.intent,'w')
    p=x.reopen(); ms=recovered(x,p); before=x.snapshot()
    r=read(x,p,ms); assert r.receipt_ref==result.receipt_ref and r.approval_ref==rid and r.fence==1
    assert r.status=='SYNTHETIC_COMPLETED' and r.execution_allowed is False and len(r.evidence_sha256)==64
    with ThreadPoolExecutor(3) as pool: assert all(v==r for v in pool.map(lambda _:read(x,p,ms),range(6)))
    assert x.snapshot()==before
    with pytest.raises(DispatchBlocked,match='INERT_RECEIPT_ONLY'):read(x,p,ms,task=x.other.task.task_id)
    with pytest.raises(DispatchBlocked,match='MISSION_ACCESS_DENIED'):read(x,p,ms,request={})


def test_no_receipt_before_claim_and_after_cancellation(composed):
    x=composed;p=x.reopen(); ms=recovered(x,p)
    with pytest.raises(DispatchBlocked,match='RECEIPT_NOT_COMPLETED'):read(x,p,ms)
    x.approve(x.intent); l=p.worker.claim(x.intent,'w');p.worker.reserve(x.intent,l)
    p.store.cancel(l.tenant,l.mission)
    with pytest.raises(DispatchBlocked,match='RECEIPT_MISSION_INACTIVE'):read(x,p,ms)
    assert not x.snapshot()['dg07_receipt']


def test_hash_and_outbox_disagreement_denied(composed):
    x=composed;x.approve(x.intent);p=x.reopen();p.worker.run_once(x.intent,'w')
    with p.store.engine.begin() as db:
        # Tamper only a disposable database, not the source tree.
        from sqlalchemy import select
        row=db.execute(select(outbox).where(outbox.c.kind=='WorkCompleted')).mappings().one()
        v=json.loads(row['payload']);v['lab_authorization']['payload_sha256']='a'*64
        db.execute(update(outbox).where(outbox.c.tenant==row['tenant'],outbox.c.mission==row['mission'],outbox.c.seq==row['seq']).values(payload=json.dumps(v)))
    with pytest.raises(DispatchBlocked,match='RECEIPT_INTEGRITY_DENIED'):read(x,p,recovered(x,p))


def test_app_cannot_launder_scope_as_catalog(app_request):
    x,a,g,jid,port,ms,i,p,intent=app_request
    x.approve(x.intent)
    intent=replace(intent,binding=replace(intent.binding,candidate=replace(intent.binding.candidate,scopes=frozenset({'catalog.read'}))))
    before=x.snapshot()
    with pytest.raises(PermissionError):p.ledger.request(intent)
    with pytest.raises(DispatchBlocked,match='DG06_EXECUTION_NOT_AUTHORIZED'):
        prepare_task_app(missions=ms,approvals=p.ledger,request=a.request,mission_id=i.mission.mission_id,task_id=i.task.task_id,intent=intent)
    assert port.grant_calls==0 and x.snapshot()==before


def test_receipt_not_returned_after_queue_revocation(composed):
    x=composed;x.approve(x.intent);p=x.reopen();p.worker.run_once(x.intent,'w')
    p.store.cancel(x.item.mission.tenant_id,x.item.mission.mission_id)
    with pytest.raises(DispatchBlocked,match='RECEIPT_MISSION_INACTIVE'):read(x,p,recovered(x,p))

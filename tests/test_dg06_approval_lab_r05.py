from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import sqlite3
import pytest
from sqlalchemy.orm import Session
from sqlalchemy import select
from orkio_v2.auth import Principal
from orkio_v2.models import User, Membership, Thread, ThreadParticipant
from orkio_v2.services.dg06_approval_lab import ApprovalLedger, Intent
from orkio_v2.services.dg08_marketplace_quota import Binding
from test_dg08_marketplace_server_r04 import lab

@pytest.fixture
def authority(lab,tmp_path):
    a=lab.a; b=Binding('tenant','user','thread','exec','req','mission','task','chair',lab.c)
    with Session(lab.engine) as db:
        db.add(User(id='approver',external_subject='approversub',email='approver@example.test',display_name='Approver'));db.flush()
        db.add_all([Membership(tenant_id='tenant',user_id='approver',role='admin',active=True),Thread(id='thread',tenant_id='tenant',created_by='user')]);db.flush()
        db.add(ThreadParticipant(tenant_id='tenant',thread_id='thread',user_id='user',history_access='full_thread',allowed_agent_ids=['chair'],active=True));db.commit()
    state=SimpleNamespace(a=a,human=Principal('approver','tenant',(),external_subject='approversub'),fence=1,now=lab.now)
    args=dict(session_factory=lambda:Session(lab.engine),settings=SimpleNamespace(platform_owner_subject=''),assignment_port=lambda:state.a,human_port=lambda:state.human,fence_port=lambda _:state.fence,approvers=frozenset({('tenant','approver')}),clock=lambda:state.now,lab_only=True)
    path=tmp_path/'approvals.sqlite3'; ledger=ApprovalLedger(path,**args); intent=Intent(b,'marketplace','a'*64,1)
    return SimpleNamespace(ledger=ledger,intent=intent,state=state,lab=lab,path=path,args=args)

def test_real_consumer_before_after_revoke(authority):
    x=authority;l=x.ledger;i=x.intent;port=l.marketplace_port(i);ports=replace(x.lab.ports,grant=port)
    assert x.lab.run(ports=ports).reason=='IAM_GRANT_DENIED'
    rid=l.request(i); assert port(i.binding) is None
    receipt=l.approve(rid,i);assert receipt.execution_allowed is False
    p=x.lab.run(ports=ports);assert p.reason=='ELIGIBLE_PROPOSAL_ONLY' and not p.execution_allowed and not p.charge_allowed and not p.reservation_allowed
    assert ApprovalLedger(x.path,**x.args).marketplace_port(i)(i.binding).grant_id==rid
    l.revoke(rid,i);assert x.lab.run(ports=ports).reason=='IAM_GRANT_DENIED'

@pytest.mark.parametrize('mode',['self','wrongtenant','forgedsubject','role_claim','no_human'])
def test_approval_authority(authority,mode):
    x=authority;l=x.ledger;i=x.intent;rid=l.request(i)
    h=x.state.human
    x.state.human={'self':x.lab.a.principal,'wrongtenant':replace(h,tenant_id='other'),'forgedsubject':replace(h,external_subject='fake'),'role_claim':replace(x.lab.a.principal,roles=('platform_owner',)),'no_human':None}[mode]
    with pytest.raises((PermissionError,ValueError)):l.approve(rid,i)
    assert l.marketplace_port(i)(i.binding) is None

@pytest.mark.parametrize('mode',['member','approver','thread','agent','fence','expiry','assignment','db_error'])
def test_revalidation(authority,mode):
    x=authority;l=x.ledger;i=x.intent;rid=l.request(i);l.approve(rid,i)
    with Session(x.lab.engine) as db:
        if mode in ('member','approver'):db.scalar(select(Membership).where(Membership.user_id==('user' if mode=='member' else 'approver'))).active=False
        if mode=='thread':db.scalar(select(ThreadParticipant)).active=False
        if mode=='agent':db.scalar(select(ThreadParticipant)).allowed_agent_ids=['other']
        db.commit()
    if mode=='fence':x.state.fence=2
    if mode=='expiry':x.state.now+=timedelta(minutes=5)
    if mode=='assignment':x.state.a=replace(x.state.a,task=replace(x.state.a.task,task_id='changed'))
    if mode=='db_error':l.sessions=lambda:(_ for _ in ()).throw(RuntimeError('offline'))
    assert l.marketplace_port(i)(i.binding) is None

@pytest.mark.parametrize('field,value',[('tenant_id','other'),('user_id','other'),('thread_id','other'),('agent_id','other'),('task_id','other'),('mission_id','other'),('execution_id','other'),('correlation_id','other')])
def test_wrong_binding(authority,field,value):
    x=authority;i=x.intent;rid=x.ledger.request(i);x.ledger.approve(rid,i)
    assert x.ledger.marketplace_port(i)(replace(i.binding,**{field:value})) is None

@pytest.mark.parametrize('change',[{'payload_sha256':'b'*64},{'fence':2},{'kind':'execution'}])
def test_intent_pin(authority,change):
    x=authority;i=x.intent;rid=x.ledger.request(i);x.ledger.approve(rid,i)
    j=replace(i,**change);assert x.ledger.marketplace_port(j)(j.binding) is None

@pytest.mark.parametrize('scopes',[frozenset({'documents.read'}),frozenset({'calendar.read'}),frozenset({'catalog.read','documents.read'})])
def test_scope_deny(authority,scopes):
    x=authority;i=x.intent;j=replace(i,binding=replace(i.binding,candidate=replace(i.binding.candidate,scopes=scopes)))
    with pytest.raises(PermissionError):x.ledger.request(j)

def test_execution_receipt_not_runtime_authority(authority):
    x=authority;i=replace(x.intent,kind='execution');rid=x.ledger.request(i)
    assert x.ledger.execution_approval(i) is None
    x.ledger.approve(rid,i);a=x.ledger.execution_approval(i);assert a.approval_id==rid and a.execution_allowed is False
    assert x.ledger.marketplace_port(i)(i.binding) is None
    x.ledger.revoke(rid,i);assert x.ledger.execution_approval(i) is None

def test_replay_denied(authority):
    x=authority;i=x.intent;r=x.ledger.request(i);x.ledger.approve(r,i)
    with pytest.raises(PermissionError):x.ledger.approve(r,i)
    with pytest.raises(sqlite3.IntegrityError):x.ledger.request(i)
    x.ledger.revoke(r,i)
    with pytest.raises(PermissionError):x.ledger.approve(r,i)

def test_concurrent_double_approval(authority):
    from concurrent.futures import ThreadPoolExecutor
    x=authority;i=x.intent;rid=x.ledger.request(i)
    def approve():
        try: return x.ledger.approve(rid,i).approval_id
        except PermissionError: return 'DENY'
    # Each approval has its own ledger transaction; authority fixture is in-memory
    # SQLite and thus not cross-thread safe. Keep IAM resolution in main thread
    # for this narrow ledger serialization test, explicitly not IAM concurrency.
    requester=x.lab.a.principal
    x.ledger._assignment=lambda _:requester
    x.ledger._approver=lambda p,r:None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:approve(),range(2)))
    assert sorted(results)==sorted([rid,'DENY'])


def test_revocation_visible_across_ledger_instances(authority):
    x=authority;i=x.intent;rid=x.ledger.request(i);x.ledger.approve(rid,i)
    other=ApprovalLedger(x.path,**x.args);assert other.marketplace_port(i)(i.binding) is not None
    x.ledger.revoke(rid,i)
    assert other.marketplace_port(i)(i.binding) is None

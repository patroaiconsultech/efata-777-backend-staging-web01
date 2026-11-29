from dataclasses import replace
from datetime import timedelta
from pathlib import Path
import sys
import pytest
from sqlalchemy import create_engine, select
from test_dg06_approval_lab_r05 import authority, lab

ROOT=Path(__file__).resolve().parents[1]
@pytest.fixture
def consumer(authority,monkeypatch,tmp_path):
    monkeypatch.syspath_prepend(str(ROOT/'tools'/'efata_dg07_lab'))
    from pg_queue import metadata,tenant_budget,mission,task,receipt,outbox
    from worker_r04 import SyntheticStore,extra,control,plan,reservation
    from consumer_r06 import DurableConsumer
    e=create_engine('sqlite:///'+str(tmp_path/'queue.sqlite3'));metadata.create_all(e);extra.create_all(e)
    s=SyntheticStore(e,sqlite_lab=True,clock=lambda:authority.state.now)
    s.seed_tenant('tenant',10);s.seed_task('tenant','mission','task',8,2,4)
    lease=s.claim('tenant','mission','worker',ttl=30)
    def make(i=authority.intent):return DurableConsumer(s,authority.ledger,i,lab_only=True)
    def rows():
        with e.connect() as db:return {t.name:db.execute(select(t)).all() for t in (tenant_budget,mission,task,receipt,outbox,control,plan,reservation)}
    yield authority,s,lease,make,rows
    e.dispose()

def test_real_dg06_dg08_r04_consumer(consumer):
    x,s,l,make,rows=consumer;c=make();before=rows()
    assert c.quota(x.intent.binding,x.state.now) is None
    rid=x.ledger.request(x.intent);x.ledger.approve(rid,x.intent)
    q=c.quota(x.intent.binding,x.state.now);assert q.remaining_units==8
    assert rows()==before
    ports=replace(x.lab.ports,grant=x.ledger.marketplace_port(x.intent),quota=c.quota)
    result=x.lab.run(ports=ports);assert result.reason=='ELIGIBLE_PROPOSAL_ONLY' and result.execution_allowed is False
    assert rows()==before
    assert s.reserve(l)
    before=rows();assert c.quota(x.intent.binding,x.state.now).remaining_units==4
    assert rows()==before
    x.ledger.revoke(rid,x.intent);assert c.quota(x.intent.binding,x.state.now) is None
    assert rows()==before

@pytest.mark.parametrize('field',['tenant_id','user_id','thread_id','mission_id','task_id','agent_id','execution_id','correlation_id'])
def test_cross_binding(consumer,field):
    x,s,l,make,rows=consumer;rid=x.ledger.request(x.intent);x.ledger.approve(rid,x.intent)
    before=rows();assert make().quota(replace(x.intent.binding,**{field:'other'}),x.state.now) is None;assert rows()==before

@pytest.mark.parametrize('mode',['kill','cancel','expire','assignment','ledger_fence','db_error'])
def test_invalidated(consumer,mode):
    x,s,l,make,rows=consumer;rid=x.ledger.request(x.intent);x.ledger.approve(rid,x.intent);c=make()
    assert c.quota(x.intent.binding,x.state.now) is not None
    if mode=='kill':s.kill('tenant')
    elif mode=='cancel':s.cancel('tenant','mission')
    elif mode=='expire':x.state.now+=timedelta(seconds=31)
    elif mode=='assignment':x.state.a=replace(x.state.a,task=replace(x.state.a.task,task_id='other'))
    elif mode=='ledger_fence':x.state.fence=2
    else:x.ledger.sessions=lambda:(_ for _ in ()).throw(RuntimeError('offline'))
    before=rows();assert c.quota(x.intent.binding,x.state.now) is None;assert rows()==before

def test_execution_never_promotes_lab_approval(consumer):
    x,s,l,make,rows=consumer;i=replace(x.intent,kind='execution');c=make(i);before=rows()
    assert c.observe_execution().status=='APPROVAL_DENIED'
    rid=x.ledger.request(i);x.ledger.approve(rid,i)
    result=c.observe_execution();assert result.approval_ref==rid and result.execution_allowed is False
    assert result.status=='APPROVAL_OBSERVED_NOT_EXECUTABLE' and rows()==before
    x.ledger.revoke(rid,i);assert c.observe_execution().status=='APPROVAL_DENIED'
    assert rows()==before

def test_quota_caps_expiry_at_lease(consumer):
    x,s,l,make,rows=consumer;rid=x.ledger.request(x.intent);x.ledger.approve(rid,x.intent)
    s.heartbeat(l,ttl=3);before=rows();q=make().quota(x.intent.binding,x.state.now)
    assert q.expires_at==x.state.now+timedelta(seconds=3) and rows()==before

def test_untrusted_composition_and_wrong_purpose(consumer):
    from consumer_r06 import DurableConsumer
    x,s,l,make,rows=consumer;before=rows()
    with pytest.raises(PermissionError):DurableConsumer(s,object(),x.intent,lab_only=True)
    with pytest.raises(PermissionError):DurableConsumer(s,x.ledger,x.intent)
    assert make().observe_execution().status=='PURPOSE_DENIED'
    assert make(replace(x.intent,kind='execution')).quota(x.intent.binding,x.state.now) is None
    assert rows()==before

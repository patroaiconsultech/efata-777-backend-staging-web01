from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import pytest
from orkio_v2.runtime.contracts import CanonicalTurnContext, RuntimeChannel, RuntimeRouteFamily
from orkio_v2.services.dg08_marketplace_preflight import Candidate, ReviewRecord
from orkio_v2.services.dg08_marketplace_quota import Binding, GrantSnapshot, QuotaSnapshot, propose

@pytest.fixture
def args():
    now = datetime(2026,11,27,tzinfo=timezone.utc)
    expiry = now + timedelta(seconds=20)
    candidate = Candidate('sample.reader','1.2.3','a'*64,frozenset({'catalog.read'}))
    turn = CanonicalTurnContext('exec','req','thread','tenant','user','team','chair','chair','chair','Chair',None,RuntimeRouteFamily.TEAM,RuntimeChannel.CHAT_JSON,True,'lab',False,False,True)
    binding = Binding('tenant','user','thread','exec','req','mission','task','chair',candidate)
    return dict(turn=turn,binding=binding,now=now,trusted_catalog=(candidate,),review=ReviewRecord('tenant','user',candidate,'review',expiry),grant=GrantSnapshot(binding,'grant',True,False,expiry,now),quota=QuotaSnapshot(binding,'quota',10,now,expiry),requested_units=4,enabled=True)

def check(args, reason):
    result = propose(**args)
    assert result.reason == reason
    assert result.execution_allowed is result.charge_allowed is result.reservation_allowed is False
    assert (result.proposal is not None) == (reason == 'ELIGIBLE_PROPOSAL_ONLY')
    return result

def test_eligible(args):
    p = check(args,'ELIGIBLE_PROPOSAL_ONLY').proposal
    assert (p.binding,p.review_id,p.grant_ref,p.quota_ref,p.requested_units)==(args['binding'],'review','grant','quota',4)
    assert p.expires_at == args['review'].expires_at

def test_no_grant(args):
    args['grant']=None; check(args,'IAM_GRANT_REQUIRED')

def test_insufficient(args):
    args['quota']=replace(args['quota'],remaining_units=3); check(args,'QUOTA_INSUFFICIENT')

def test_version_mismatch(args):
    args['binding']=replace(args['binding'],candidate=replace(args['binding'].candidate,version='1.2.4'));check(args,'CATALOG_PIN_MISMATCH')

def test_documents_blocked_even_with_grant(args):
    c=replace(args['binding'].candidate,scopes=frozenset({'documents.read'})); b=replace(args['binding'],candidate=c)
    args.update(binding=b,trusted_catalog=(c,),review=replace(args['review'],candidate=c),grant=replace(args['grant'],binding=b),quota=replace(args['quota'],binding=b)); check(args,'SEC_P0_001_DOCUMENT_SCOPE_BLOCKED')

@pytest.mark.parametrize('field,value',[('tenant_id','other'),('user_id','other'),('thread_id','other'),('execution_id','other'),('request_id','other'),('turn_owner_agent_id','other'),('ownership_locked',False),('execution_allowed',False)])
def test_context_mismatch(args,field,value):
    args['turn']=replace(args['turn'],**{field:value});check(args,'IDENTITY_OR_TURN_DENIED')

@pytest.mark.parametrize('field,value',[('allowed',False),('revoked',True),('grant_id','review')])
def test_grant_invalid(args,field,value):
    args['grant']=replace(args['grant'],**{field:value});check(args,'IAM_GRANT_DENIED')

@pytest.mark.parametrize('obj,reason',[('grant','IAM_GRANT_DENIED'),('quota','QUOTA_SNAPSHOT_DENIED')])
@pytest.mark.parametrize('field,offset',[('observed_at',-31),('observed_at',1),('expires_at',0)])
def test_freshness(args,obj,reason,field,offset):
    args[obj]=replace(args[obj],**{field:args['now']+timedelta(seconds=offset)});check(args,reason)

@pytest.mark.parametrize('obj,reason',[('grant','IAM_GRANT_DENIED'),('quota','QUOTA_SNAPSHOT_DENIED')])
@pytest.mark.parametrize('field',['tenant_id','mission_id','task_id','correlation_id','agent_id'])
def test_snapshot_binding(args,obj,reason,field):
    args[obj]=replace(args[obj],binding=replace(args['binding'],**{field:'other'}));check(args,reason)

@pytest.mark.parametrize('units',[True,-1,0,1.5,float('nan'),2**63])
def test_invalid_units(args,units):
    args['requested_units']=units;check(args,'INVALID_REQUESTED_UNITS')

def test_no_quota(args):
    args['quota']=None;check(args,'QUOTA_SNAPSHOT_REQUIRED')

def test_disabled(args):
    args['enabled']=False;check(args,'DISABLED')

def test_queue_consumer_readonly(args,tmp_path,monkeypatch):
    # Actual pinned DG07 R01B producer, not a production budget service.
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'/'efata_dg07_lab'))
    try:
        from durable_queue import Queue
        q=Queue(tmp_path/'q.db',lambda:100)
        q.submit('tenant','task',10); q.submit('other','task',999)
        before=q.state('tenant','task'); other=q.state('other','task')
        args['quota']=replace(args['quota'],remaining_units=before['budget']-before['spent'])
        check(args,'ELIGIBLE_PROPOSAL_ONLY')
        args['requested_units']=11;check(args,'QUOTA_INSUFFICIENT')
        assert q.state('tenant','task')==before and q.state('other','task')==other
        import sqlite3
        with sqlite3.connect(tmp_path/'q.db') as db:
            assert db.execute('select count(*) from receipts').fetchone()==(0,)
    finally:
        sys.path.pop(0)

def test_dg02_consumer_does_not_convert_proposal_into_approval(args):
    from orkio_v2.runtime.mission_lab import Mission, Task, delegate
    p=check(args,'ELIGIBLE_PROPOSAL_ONLY').proposal
    b=p.binding
    mission=Mission(b.mission_id,b.tenant_id,b.user_id,b.thread_id,b.agent_id,b.execution_id,b.correlation_id)
    task=Task(b.task_id,b.agent_id,b.candidate.plugin_id)
    other=Task('second','other','count')
    calls=[]
    with pytest.raises(PermissionError):
        delegate(args['turn'],mission,(task,other),(),{(task.agent_id,task.capability):lambda: calls.append('executed'),(other.agent_id,other.capability):lambda: calls.append('executed')})
    assert calls==[]

def test_repeat_proposal_no_reservation(args):
    assert check(args,'ELIGIBLE_PROPOSAL_ONLY') == check(args,'ELIGIBLE_PROPOSAL_ONLY')

@pytest.mark.parametrize('value',[True,-1,1.5,float('inf'),2**63])
def test_invalid_balance(args,value):
    args['quota']=replace(args['quota'],remaining_units=value);check(args,'QUOTA_SNAPSHOT_DENIED')

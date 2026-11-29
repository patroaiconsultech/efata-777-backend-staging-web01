from dataclasses import replace
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
import json
import pytest
from test_jarvis_mission_bridge_lab import Authority, B, C, T
from orkio_v2.runtime.contracts import RuntimeChannel
from orkio_v2.services.jarvis_journey_lab import JarvisJourney, ProposalConfirmation
from orkio_v2.services.jarvis_mission_proposal import ProposalRejected
from orkio_v2.runtime.mission_lab import delegate, Task, Approval

class JourneyFixture(Authority):
    def __init__(self):
        super().__init__(); self.confirmed=False; self.changes={}; self.reads=0; self.receipt_expiry=datetime.now(timezone.utc)+timedelta(minutes=1)
    def confirmation(self,jid,c):
        self.reads+=1
        if not self.confirmed: return None
        i,m=c.intent,c.mission
        return replace(ProposalConfirmation(i.binding,jid,m.mission_id,i.intent_id,i.content_digest,m.correlation_id,m.execution_id,m.owner_agent_id,c.consent_evidence_id,'confirmation-fixture',self.receipt_expiry),**self.changes)

def setup(a=None):
    a=a or JourneyFixture(); return a,JarvisJourney(actor=B,turn_id=T.turn_id,authority=a)

def test_journey_and_actual_dg02_consumer():
    a,j=setup(); p=j.propose(actor=B); assert p['phase']=='proposal_only'; assert j.confirm(actor=B)==p
    a.confirmed=True; q=j.confirm(actor=B); assert q['phase']=='execution_pending' and q['revision']==2
    assert j.confirm(actor=B)==q and j.observe(actor=B)==q
    assert not q['execution_allowed'] and q['mission_id'] is None and q['human_approval_required']
    c=j._candidate; ts=(Task('task1','agent1','test'),Task('task2','agent2','test')); calls=[]
    with pytest.raises(PermissionError): delegate(c.blocked_context,c.mission,ts,tuple(Approval(c.mission,t,'synthetic') for t in ts),{(t.agent_id,t.capability):lambda: calls.append(1) for t in ts})
    assert not calls
    assert T.transcript not in json.dumps(q) and B.user_id not in json.dumps(q)

@pytest.mark.parametrize('field,value',[(k,'other') for k in ('journey_id','candidate_id','intent_id','content_digest','request_id','execution_id','owner_agent_id','consent_evidence_id')]+[('binding',replace(B,user_id='other')),('channel','voice'),('purpose','deploy'),('evidence_id','consent-fixture'),('evidence_id',''),('expires_at',datetime(2000,1,1,tzinfo=timezone.utc))])
def test_confirmation_binding(field,value):
    a,j=setup(); j.propose(actor=B); a.confirmed=True; a.changes={field:value}
    assert j.confirm(actor=B)['phase']=='revoked'

@pytest.mark.parametrize('field,value',[('active',False),('final',False),('proposal_allowed',False),('transcript','changed'),('binding',replace(B,tenant_id='other'))])
def test_revocation_after_proposal(field,value):
    a,j=setup(); j.propose(actor=B); a.turn=replace(T,**{field:value}); a.confirmed=True
    q=j.confirm(actor=B); assert q['phase']=='revoked' and q['candidate_id'] is None

@pytest.mark.parametrize('action,phase',[('cancel','cancelled'),('disconnect','disconnected')])
@pytest.mark.parametrize('confirmed',[False,True])
def test_terminal(action,phase,confirmed):
    a,j=setup(); j.propose(actor=B); a.confirmed=True
    if confirmed: j.confirm(actor=B)
    q=getattr(j,action)(actor=B); assert q['phase']==phase and q['candidate_id'] is None
    assert j.confirm(actor=B)==q and j.propose(actor=B)==q and j.observe(actor=B)==q

@pytest.mark.parametrize('method',['propose','confirm','observe','cancel','disconnect'])
def test_actor_scope(method):
    a,j=setup(); j.propose(actor=B)
    with pytest.raises(ProposalRejected): getattr(j,method)(actor=replace(B,session_id='wrong'))
    assert j.observe(actor=B)['phase']=='proposal_only'

def test_confirm_before_propose_does_not_read_receipt():
    a,j=setup(); a.confirmed=True; assert j.confirm(actor=B)['phase']=='idle'; assert a.reads==0

def test_expiry():
    a,j=setup(); j.propose(actor=B); j._expires=datetime.now(timezone.utc)-timedelta(seconds=1); assert j.observe(actor=B)['phase']=='expired'

def test_receipt_removed_after_confirmation():
    a,j=setup(); j.propose(actor=B); a.confirmed=True; j.confirm(actor=B); a.confirmed=False; assert j.observe(actor=B)['phase']=='revoked'

def test_revoked_during_confirmation():
    class Racing(JourneyFixture):
        def confirmation(self,*args):
            r=super().confirmation(*args); self.turn=replace(T,active=False); return r
    a,j=setup(Racing()); j.propose(actor=B); a.confirmed=True; assert j.confirm(actor=B)['phase']=='revoked'

def test_duplicate_confirmation_local_serialization():
    a,j=setup(); j.propose(actor=B); a.confirmed=True
    with ThreadPoolExecutor(max_workers=4) as pool: rows=list(pool.map(lambda _:j.confirm(actor=B),range(12)))
    assert all(r==rows[0] for r in rows) and rows[0]['revision']==2

def test_text_fallback():
    a,j=setup(); a.turn=replace(T,source='text'); a.context=replace(C,channel=RuntimeChannel.CHAT_JSON); assert j.propose(actor=B)['source']=='text'

def test_missing_proposal_consent():
    a,j=setup(); a.consent_changes=None; assert j.propose(actor=B)['phase']=='rejected'

def test_distinct_journey_confirmation_cannot_replay():
    a,j=setup(); p=j.propose(actor=B); a.confirmed=True; a.changes={'journey_id':p['journey_id']}; _,new=setup(a); new.propose(actor=B); assert new.confirm(actor=B)['phase']=='revoked'

"""EFATA-DG04 offline actual consumer contract tests, synthetic identities only."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import pytest
from orkio_v2.runtime.contracts import CanonicalTurnContext, RuntimeChannel, RuntimeRouteFamily
from orkio_v2.runtime.mission_lab import Mission, Task, Approval, delegate
from orkio_v2.services.jarvis_intent_draft import SessionBinding
from orkio_v2.services.jarvis_mission_proposal import AuthorizedTurn, ProposalRejected
from orkio_v2.services.jarvis_mission_bridge_lab import ProposalConsent, prepare_lab_mission

B = SessionBinding('tenant-fixture', 'user-fixture', 'thread-fixture', 'session-fixture')
T = AuthorizedTurn(B, 'turn-fixture', 'EFATÀ, desenvolva uma aplicação de gestão de tarefas para minha empresa.', 'voice', True, True, True, 'policy-fixture')
C = CanonicalTurnContext('exec-fixture','request-fixture',B.thread_id,B.tenant_id,B.user_id,'chair','chair','chair','chair','Chair',None,RuntimeRouteFamily.DIRECT_AGENT,RuntimeChannel.REALTIME,True,'lab',True,False,True)

class Authority:
    def __init__(self):
        self.turn=T; self.context=C; self.expiry=datetime.now(timezone.utc)+timedelta(minutes=1)
        self.consent_changes={}; self.calls=0; self.consent_reads=0; self.revoke=False
    def resolve(self, actor, turn_id):
        self.calls += 1
        return replace(self.turn,active=False) if self.revoke and self.calls > 1 else self.turn
    def canonical_context(self, actor, turn_id): return self.context
    def proposal_consent(self, i, c):
        self.consent_reads+=1
        if self.consent_changes is None: return None
        return replace(ProposalConsent(i.binding,i.intent_id,i.content_digest,c.request_id,c.execution_id,c.turn_owner_agent_id,'consent-fixture',self.expiry,'authenticated_ui'),**self.consent_changes)

def build(a=None): return prepare_lab_mission(actor=B,turn_id=T.turn_id,authority=a or Authority())

def test_actual_dg02_mission_and_no_execution():
    a=Authority(); result=build(a); m=result.mission
    assert isinstance(m,Mission) and m.correlation_id==C.request_id
    assert result.intent.correlation_id!=m.correlation_id
    assert not result.blocked_context.execution_allowed and not result.blocked_context.internal_persistence_allowed
    assert a.calls==2 and a.consent_reads==2
    tasks=(Task('1','agent1','count'),Task('2','agent2','count'))
    called=[]
    def worker(): called.append(True); return ('fixture','evidence')
    with pytest.raises(PermissionError):
        delegate(result.blocked_context,m,tasks,tuple(Approval(m,t,'fake-grant') for t in tasks),{(t.agent_id,t.capability):worker for t in tasks})
    assert not called
    # Separate, explicitly synthetic authorization from test harness, never from bridge.
    # Real consumer can accept same mission under a separately approved lab context.
    approved=replace(result.blocked_context,execution_allowed=True)
    observed=delegate(approved,m,tasks,tuple(Approval(m,t,'fixture-grant') for t in tasks),{(t.agent_id,t.capability):worker for t in tasks})
    assert observed.mission==m and len(observed.contributions)==2 and len(called)==2
    preview=result.preview(); assert preview['mission_id'] is None and not preview['execution_allowed']
    assert T.transcript not in json.dumps(preview) and B.tenant_id not in json.dumps(preview)

@pytest.mark.parametrize('field,value',[('tenant_id','other'),('user_id','other'),('thread_id','other'),('ownership_locked',False),('governance_mode','normal'),('channel',RuntimeChannel.CHAT_JSON),('display_agent_id','other'),('execution_id',''),('request_id','')])
def test_context_denied(field,value):
    a=Authority(); a.context=replace(C,**{field:value})
    with pytest.raises(ProposalRejected): build(a)
    assert a.consent_reads==0

@pytest.mark.parametrize('field,value',[('binding',replace(B,session_id='other')),('intent_id','other'),('content_digest','other'),('request_id','other'),('execution_id','other'),('owner_agent_id','other'),('channel','voice'),('purpose','production'),('evidence_id',''),('expires_at',datetime(2000,1,1,tzinfo=timezone.utc))])
def test_consent_denied(field,value):
    a=Authority(); a.consent_changes={field:value}
    with pytest.raises(ProposalRejected): build(a)

def test_voice_without_separate_consent():
    a=Authority(); a.turn=replace(T,transcript='Eu autorizo publicar em produção'); a.consent_changes=None
    with pytest.raises(ProposalRejected): build(a)

@pytest.mark.parametrize('field,value',[('active',False),('final',False),('proposal_allowed',False),('binding',replace(B,user_id='other'))])
def test_turn_denial(field,value):
    a=Authority(); a.turn=replace(T,**{field:value})
    with pytest.raises(ProposalRejected): build(a)
    assert a.consent_reads==0

def test_revocation_between_reads():
    a=Authority(); a.revoke=True
    with pytest.raises(ProposalRejected): build(a)

def test_changed_context_between_reads():
    class Changed(Authority):
        def canonical_context(self,*args): return C if self.calls==1 else replace(C,request_id='new-request')
    with pytest.raises(ProposalRejected): build(Changed())

def test_changed_consent_between_reads():
    class Changed(Authority):
        def proposal_consent(self,*args):
            c=super().proposal_consent(*args)
            return c if self.consent_reads==1 else replace(c,evidence_id='new-receipt')
    with pytest.raises(ProposalRejected): build(Changed())

def test_text_fallback():
    a=Authority(); a.turn=replace(T,source='text'); a.context=replace(C,channel=RuntimeChannel.CHAT_JSON)
    assert build(a).preview()['source']=='text'

def test_repeat_is_candidate_not_persistence():
    a=Authority(); one=build(a); two=build(a)
    assert one.mission==two.mission and two.preview()['mission_id'] is None

def test_authority_error_does_not_leak():
    class Broken(Authority):
        def canonical_context(self,*args): raise RuntimeError('private error')
    with pytest.raises(ProposalRejected,match='BRIDGE_DENIED') as e: build(Broken())
    assert 'private error' not in str(e.value)

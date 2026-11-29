"""Contract-only synthetic cases; no authorization is enacted."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import pytest
from document_grants_contract_r04 import DocumentVersion, Context, Grant, evaluate_proposal

NOW=datetime(2026,11,27,tzinfo=timezone.utc)
DOC=DocumentVersion('t','physical-v1',1,'team','INSTITUTIONAL','restricted',True,4)
CTX=Context('t','u','a','USER','team',frozenset({'u','v'}),frozenset({'u','v'}),frozenset({'a'}),True,4)
GRANTS=tuple(Grant('t','physical-v1',1,'team',kind,id,'requester','approver','APPROVED',NOW+timedelta(hours=1),4) for kind,id in [('USER','u'),('USER','v'),('AGENT','a')])
DENY='DENY_PROPOSED_CONTRACT'


def decision(doc=DOC,ctx=CTX,grants=GRANTS,epoch=4):
    return evaluate_proposal(doc,ctx,grants,authorized_approvers=frozenset({'approver'}),now=NOW,current_epoch=epoch)


def test_intersection_only_matches_proposal_never_runtime():
    assert decision()=='MATCH_PROPOSAL_ONLY_RUNTIME_DENY'


@pytest.mark.parametrize('index',[0,1,2])
def test_missing_user_agent_or_audience_grant(index):
    assert decision(grants=GRANTS[:index]+GRANTS[index+1:])==DENY


@pytest.mark.parametrize('changes',[{'agent_id':''},{'tenant_id':'other'},{'principal_kind':'SERVICE'},
    {'audience':None},{'audience':frozenset({'u','v','new'})},{'audience_future_safe':False},
    {'active_members':frozenset({'u'})},{'active_agents':frozenset()},{'epoch':3},{'purpose':'chat'}])
def test_context_denials(changes):
    assert decision(ctx=replace(CTX,**changes))==DENY


@pytest.mark.parametrize('changes',[{'scope':'PLATFORM'},{'version':2},{'classification':None},{'active':False},{'document_id':'physical-v2'}])
def test_doc_denials(changes):
    assert decision(doc=replace(DOC,**changes))==DENY


@pytest.mark.parametrize('changes',[{'requester':'approver'},{'approver':'untrusted'},{'status':'REVOKED'},
    {'expires_at':NOW},{'policy_version':'old'},{'epoch':3},{'purpose':'chat'}, {'tenant_id':'other'}, {'version':2}])
def test_invalid_grant_not_authority(changes):
    assert decision(grants=(replace(GRANTS[0],**changes),*GRANTS[1:]))==DENY


def test_epoch_revocation_denies_old_snapshot():
    assert decision(epoch=5)==DENY


def test_personal_scope_cannot_be_shared_with_other_users():
    assert decision(doc=replace(DOC,scope='PERSONAL',owner_user_id='u'))==DENY
    assert decision(doc=replace(DOC,scope='PERSONAL',owner_user_id='v'))==DENY


def test_ambiguous_duplicate_revoked_binding_denies():
    assert decision(grants=GRANTS+(replace(GRANTS[0],status='REVOKED'),))==DENY

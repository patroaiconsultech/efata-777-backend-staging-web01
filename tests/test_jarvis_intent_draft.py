from dataclasses import replace
import pytest
from orkio_v2.services.jarvis_intent_draft import SessionBinding, build_draft

B = SessionBinding('tenant-a', 'user-a', 'thread-a', 'session-a')


def draft(**kw):
    args = dict(authenticated=B, session_owner=B, turn_id='turn-a', transcript='Crie um aplicativo de tarefas', source='voice', final=True, session_active=True)
    args.update(kw)
    return build_draft(**args)


def test_proposal_only_even_for_critical_command():
    d = draft(transcript='Publique em produção')
    assert d.status == 'proposal_only'
    assert d.human_approval_required is True and d.execution_allowed is False


def test_replay_key_and_conflict_digest():
    a = draft()
    assert a == draft()
    b = draft(transcript='Outra intenção')
    assert a.request_key == b.request_key and a.content_digest != b.content_digest


@pytest.mark.parametrize('field', ['tenant_id', 'user_id', 'thread_id', 'session_id'])
def test_binding_mismatch(field):
    with pytest.raises(ValueError, match='JARVIS_SESSION_NOT_AUTHORIZED'):
        draft(session_owner=replace(B, **{field:'other'}))


@pytest.mark.parametrize('kw,code', [({'final':False}, 'FINAL_TURN_REQUIRED'), ({'session_active':False}, 'SESSION_NOT_AUTHORIZED'), ({'turn_id':'\n'}, 'INVALID_IDENTIFIER'), ({'transcript':' '}, 'INVALID_TRANSCRIPT'), ({'transcript':'x'*100001}, 'INVALID_TRANSCRIPT'), ({'source':'image'}, 'INVALID_SOURCE')])
def test_reject(kw,code):
    with pytest.raises(ValueError, match=code):
        draft(**kw)


def test_text_fallback():
    assert draft(source='text').source == 'text'


def test_scope_separates_keys():
    other = replace(B, tenant_id='tenant-b')
    assert draft(authenticated=other, session_owner=other).request_key != draft().request_key

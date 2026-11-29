"""Synthetic local regression: real DB selection and storage boundary spies."""
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import update
from test_knowledge_plane import db, principal, settings, create_doc
from orkio_v2.models import KnowledgeDocument, Membership
from orkio_v2.services import knowledge_retrieval as retrieval
from orkio_v2.services import large_document as large
from orkio_v2.services.blob_storage import LocalBlobStorage
from orkio_v2.services.knowledge_policy import phase0_read_is_current, phase0_read_snapshot


def doc(db, tmp_path, **kwargs):
    return create_doc(db, tmp_path, actor=principal('user-a','tenant-a'), scope='PERSONAL',
                      text='SYNTHETIC-R04', title='Safe', **kwargs)


def read(db, row, storage, **kw):
    args = dict(tenant_id='tenant-a',user_id='user-a',query='',max_chars=100,top_k=3)
    args.update(kw)
    return large.canonical_context_for_document(db, document=row, storage=storage, **args)


@pytest.mark.parametrize('kwargs',[{'tenant_id':'tenant-b','user_id':'user-b'},
                                  {'user_id':'admin-a'}, {'user_id':''},
                                  {'purpose':'team'}, {'agent_id':'wrong'}])
def test_direct_canonical_denies_scope_purpose_or_agent_before_io(db,tmp_path,kwargs):
    row=doc(db,tmp_path,agent_id='agent-a',purposes=['chat'])
    defaults={'agent_id':'agent-a'}; defaults.update(kwargs)
    spy=Mock()
    with pytest.raises(large.LargeDocumentError,match='KNOWLEDGE_READ_AUTHORIZATION_STALE'):
        read(db,row,spy,**defaults)
    assert not spy.mock_calls


@pytest.mark.parametrize('classification',['public','internal'])
def test_positive_owner_membership_version(db,tmp_path,classification):
    row=doc(db,tmp_path); row.classification=classification; db.commit()
    assert phase0_read_is_current(db,row,tenant_id='tenant-a',user_id='user-a',purpose='chat',agent_id=None)
    assert retrieval.build_knowledge_context(db,settings=settings(tmp_path),tenant_id='tenant-a',user_id='user-a',purpose='chat',execution_id='synthetic',thread_id=None,agent_id=None)


@pytest.mark.parametrize('changes',[{'classification':'restricted'},{'status':'REVOKED'},
                                    {'version':2},{'agent_id':'other'},{'allowed_purposes':['team']},
                                    {'expires_at':datetime.now(timezone.utc)-timedelta(days=1)}])
def test_snapshot_rejects_changed_db_row_even_with_stale_orm(db,tmp_path,changes):
    row=doc(db,tmp_path); snap=phase0_read_snapshot(row)
    db.execute(update(KnowledgeDocument).where(KnowledgeDocument.id==row.id).values(**changes).execution_options(synchronize_session=False)); db.commit()
    assert not phase0_read_is_current(db,row,tenant_id='tenant-a',user_id='user-a',purpose='chat',agent_id=None,snapshot=snap)
    db.refresh(row)
    assert not phase0_read_is_current(db,row,tenant_id='tenant-a',user_id='user-a',purpose='chat',agent_id=None,snapshot=snap)


@pytest.mark.parametrize('event',['document','membership'])
def test_revoke_during_raw_fetch_discards_result(db,tmp_path,monkeypatch,event):
    row=doc(db,tmp_path); original=LocalBlobStorage(tmp_path); spy=Mock()
    def get(key):
        raw=original.get(key)
        if event=='document':
            db.execute(update(KnowledgeDocument).where(KnowledgeDocument.id==row.id).values(status='REVOKED').execution_options(synchronize_session=False))
        else:
            db.execute(update(Membership).where(Membership.user_id=='user-a',Membership.tenant_id=='tenant-a').values(active=False).execution_options(synchronize_session=False))
        db.commit()
        return raw
    spy.get.side_effect=get
    monkeypatch.setattr(retrieval,'build_blob_storage',lambda _:spy)
    cfg=settings(tmp_path); cfg.knowledge_selective_context_enabled=False
    assert retrieval.build_knowledge_context(db,settings=cfg,tenant_id='tenant-a',user_id='user-a',purpose='chat',execution_id='synthetic',thread_id=None,agent_id=None) is None
    spy.get.assert_called_once()


def test_revoke_during_range_read_discards_result(db,tmp_path):
    row=doc(db,tmp_path); cfg=settings(tmp_path); storage=LocalBlobStorage(tmp_path)
    large.process_document(db,document=row,storage=storage,settings=cfg)
    spy=Mock()
    def range_read(*args):
        raw=storage.read_range(*args)
        db.execute(update(KnowledgeDocument).where(KnowledgeDocument.id==row.id).values(status='REVOKED').execution_options(synchronize_session=False)); db.commit()
        return raw
    spy.read_range.side_effect=range_read
    with pytest.raises(large.LargeDocumentError,match='KNOWLEDGE_READ_AUTHORIZATION_STALE'):
        read(db,row,spy)
    spy.read_range.assert_called_once()


def test_inactive_membership_before_fetch(db,tmp_path,monkeypatch):
    doc(db,tmp_path)
    db.execute(update(Membership).where(Membership.user_id=='user-a').values(active=False)); db.commit()
    storage=Mock(); monkeypatch.setattr(retrieval,'build_blob_storage',lambda _:storage)
    assert retrieval.build_knowledge_context(db,settings=settings(tmp_path),tenant_id='tenant-a',user_id='user-a',purpose='chat',execution_id='synthetic',thread_id=None,agent_id=None) is None
    assert not storage.mock_calls


def test_db_error_no_last_known_allow(db,tmp_path,monkeypatch):
    row=doc(db,tmp_path)
    monkeypatch.setattr(db,'execute',Mock(side_effect=RuntimeError('synthetic DB outage')))
    spy=Mock()
    with pytest.raises(large.LargeDocumentError,match='KNOWLEDGE_READ_AUTHORIZATION_STALE'):
        read(db,row,spy)
    assert not spy.mock_calls

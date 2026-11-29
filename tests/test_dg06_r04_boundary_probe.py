"""Identical pre/post regression probe for two formerly unguarded boundaries."""
from unittest.mock import Mock
import pytest
from sqlalchemy import update
from test_knowledge_plane import db, principal, settings, create_doc
from orkio_v2.models import Membership
from orkio_v2.services import large_document as large, knowledge_retrieval as retrieval
from orkio_v2.services.blob_storage import LocalBlobStorage


def test_cross_tenant_canonical_never_reads(db,tmp_path):
    row=create_doc(db,tmp_path,actor=principal('user-a','tenant-a'),scope='PERSONAL',text='SYNTHETIC',title='Probe')
    storage=LocalBlobStorage(tmp_path)
    large.process_document(db,document=row,storage=storage,settings=settings(tmp_path))
    spy=Mock(wraps=storage)
    with pytest.raises(large.LargeDocumentError):
        large.canonical_context_for_document(db,document=row,storage=spy,tenant_id='tenant-b',user_id='user-b',query='',max_chars=100,top_k=1)
    spy.read_range.assert_not_called()


def test_revoked_membership_never_fetches(db,tmp_path,monkeypatch):
    create_doc(db,tmp_path,actor=principal('user-a','tenant-a'),scope='PERSONAL',text='SYNTHETIC',title='Probe')
    db.execute(update(Membership).where(Membership.user_id=='user-a').values(active=False)); db.commit()
    spy=Mock(wraps=LocalBlobStorage(tmp_path)); monkeypatch.setattr(retrieval,'build_blob_storage',lambda _:spy)
    cfg=settings(tmp_path); cfg.knowledge_selective_context_enabled=False
    result=retrieval.build_knowledge_context(db,settings=cfg,tenant_id='tenant-a',user_id='user-a',purpose='chat',execution_id='synthetic',thread_id=None,agent_id=None)
    spy.get.assert_not_called()
    assert result is None

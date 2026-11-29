"""Synthetic-only proof of the phase-0 classification barrier."""
from unittest.mock import Mock
import pytest
from test_knowledge_plane import db, principal, settings, create_doc
from orkio_v2.services import knowledge_retrieval as retrieval
from orkio_v2.services import large_document as large
from orkio_v2.services import knowledge_repository as repo
from orkio_v2.services.knowledge_policy import KnowledgePolicyError, may_consume_without_document_grants
from orkio_v2.config import get_settings
from conftest import headers

@pytest.mark.parametrize('classification',[None,'','unknown','INTERNAL',' internal ','confidential','restricted',False])
def test_exact_classification_allowlist(classification):
    assert not may_consume_without_document_grants(classification)

@pytest.mark.parametrize('classification',['public','internal'])
def test_legacy_allowed_classification(classification):
    assert may_consume_without_document_grants(classification)

@pytest.mark.parametrize('classification',['confidential','restricted','unknown'])
@pytest.mark.parametrize('purpose',['chat','team','realtime'])
def test_selective_and_raw_denied_before_storage(db,tmp_path,monkeypatch,classification,purpose):
    row=create_doc(db,tmp_path,actor=principal('user-a','tenant-a'),scope='PERSONAL',text='SYNTHETIC',title='synthetic')
    row.classification=classification; db.commit()
    storage=Mock(side_effect=AssertionError('storage initialized for denied document'))
    canonical=Mock(side_effect=AssertionError('canonical path called'))
    monkeypatch.setattr(retrieval,'build_blob_storage',storage)
    monkeypatch.setattr(retrieval,'canonical_context_for_document',canonical)
    cfg=settings(tmp_path); cfg.knowledge_selective_context_enabled=True
    result=retrieval.build_knowledge_context(db,settings=cfg,tenant_id='tenant-a',user_id='user-a',purpose=purpose,execution_id='exec',thread_id=None,agent_id='orkio')
    assert result is None
    storage.assert_not_called(); canonical.assert_not_called()

@pytest.mark.parametrize('classification',['confidential','restricted','unknown'])
def test_internal_consumers_deny_before_db_and_storage(classification):
    document=Mock(classification=classification); db=Mock(); storage=Mock(); cfg=Mock()
    actor=Mock()
    for invoke in [lambda: large.process_document(db,document=document,storage=storage,settings=cfg),
                   lambda: large.structure_payload(db,document=document),
                   lambda: large.save_selection(db,document=document,principal=actor,mode='AUTO',section_ids=[]),
                   lambda: large.canonical_context_for_document(db,storage=storage,document=document,tenant_id='a',user_id='u',query='',max_chars=100,top_k=1)]:
        with pytest.raises(large.LargeDocumentError) as exc: invoke()
        assert exc.value.status_code==403
    assert not db.mock_calls and not storage.mock_calls

@pytest.mark.parametrize('scope,actor,tenant,owner',[('PERSONAL',('user-a','tenant-a','member'),'tenant-a','user-a'),('INSTITUTIONAL',('admin-a','tenant-a','admin'),'tenant-a',None),('PLATFORM',('admin-a','tenant-a','platform_owner'),None,None)])
def test_navigator_denies_even_admin_or_owner(scope,actor,tenant,owner):
    db=Mock(); db.get.return_value=Mock(scope=scope,tenant_id=tenant,owner_user_id=owner,status='ACTIVE',classification='restricted')
    with pytest.raises(large.LargeDocumentError) as exc:
        large.visible_document_for_navigator(db,document_id='synthetic',principal=principal(*actor))
    assert exc.value.status_code==404

@pytest.mark.parametrize('classification',['confidential','restricted','unknown'])
def test_publish_and_supersede_denied_before_mutation(db,tmp_path,classification):
    actor=principal('admin-a','tenant-a','admin')
    row=create_doc(db,tmp_path,actor=actor,scope='INSTITUTIONAL',text='SYNTHETIC',title='Draft')
    row.classification=classification; db.commit()
    with pytest.raises(KnowledgePolicyError): repo.publish_document(db,principal=actor,document_id=row.id)
    assert row.status=='DRAFT'
    row.classification='internal'; db.commit(); repo.publish_document(db,principal=actor,document_id=row.id)
    storage=Mock(); common=dict(principal=actor,document_id=row.id,title=None,filename='new.txt',mime_type='text/plain',classification=classification,allowed_purposes=None,agent_id=None,expires_at=None,storage=storage)
    with pytest.raises(KnowledgePolicyError): repo.supersede_document(db,data=b'new',digest=None,**common)
    with pytest.raises(KnowledgePolicyError): repo.supersede_document_from_file(db,source_path=tmp_path/'new.txt',size_bytes=3,digest='0'*64,**common)
    assert row.status=='ACTIVE' and row.version==1 and not storage.mock_calls

@pytest.mark.parametrize('classification',['confidential','restricted'])
def test_http_navigator_and_process_deny(client,tmp_path,monkeypatch,classification):
    cfg=get_settings()
    for k,v in {'artifact_storage_path':str(tmp_path),'knowledge_plane_enabled':True,'large_document_pipeline_enabled':True,'knowledge_selective_context_enabled':True,'knowledge_large_document_auto_process_bytes':32000000}.items():
        monkeypatch.setattr(cfg,k,v,raising=False)
    # The upload can store source without authorizing semantic processing.
    from orkio_v2.services.blob_storage import LocalBlobStorage
    spy=Mock(side_effect=AssertionError('restricted source materialized'))
    monkeypatch.setattr(LocalBlobStorage,'materialize',spy)
    uploaded=client.post('/api/v2/knowledge',headers=headers(),data={'scope':'PERSONAL','title':'Synthetic','classification':classification},files={'file':('safe.txt',b'SYNTHETIC','text/plain')})
    assert uploaded.status_code==200,uploaded.text
    document_id=uploaded.json()['id']; root=f'/api/v2/knowledge/{document_id}'
    for path in ('structure','content'):
        response=client.get(f'{root}/{path}',headers=headers())
        assert response.status_code==404,response.text
    response=client.put(f'{root}/selection',headers=headers(),json={'mode':'AUTO','section_ids':[]})
    assert response.status_code==404,response.text
    response=client.post(f'{root}/process',headers=headers())
    assert response.status_code==403,response.text
    spy.assert_not_called()

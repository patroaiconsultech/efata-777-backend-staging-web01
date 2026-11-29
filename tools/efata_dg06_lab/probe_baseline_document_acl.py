"""Negative regression probe: run explicitly in official backend lab; expected FAIL on unsafe baseline."""
import pytest
from test_knowledge_plane import db, principal, settings, create_doc
from orkio_v2.services import knowledge_retrieval as retrieval

@pytest.mark.parametrize('purpose',['chat','team','realtime'])
@pytest.mark.parametrize('classification',['confidential','restricted'])
def test_sensitive_document_never_reaches_content_store(db,tmp_path,monkeypatch,purpose,classification):
    row=create_doc(db,tmp_path,actor=principal('user-a','tenant-a'),scope='PERSONAL',text='SYNTHETIC TEST',title='Synthetic fixture',purposes=['chat','team','realtime'])
    row.classification=classification
    db.commit()
    reads=[]
    original=retrieval.build_blob_storage
    def tracked(settings):
        storage=original(settings)
        class Spy:
            def get(self,key):
                reads.append(1)
                return storage.get(key)
            def __getattr__(self,name):
                return getattr(storage,name)
        return Spy()
    monkeypatch.setattr(retrieval,'build_blob_storage',tracked)
    config=settings(tmp_path)
    bundle=retrieval.build_knowledge_context(db,settings=config,tenant_id='tenant-a',user_id='user-a',purpose=purpose,execution_id='synthetic-exec',thread_id=None,agent_id='orkio')
    assert reads == [], 'Denied classification must be decided before content read'
    assert bundle is None

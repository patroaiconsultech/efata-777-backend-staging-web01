"""HTTP TestClient with synthetic data and real existing routes, no provider."""
from unittest.mock import Mock
import pytest
from sqlalchemy import select
from conftest import headers, Testing
from orkio_v2.config import get_settings
from orkio_v2.models import KnowledgeDocument
from orkio_v2.services.blob_storage import LocalBlobStorage

@pytest.mark.parametrize('classification',['confidential','restricted'])
def test_existing_derivative_is_denied_before_preview_io(client,tmp_path,monkeypatch,classification):
    cfg=get_settings()
    for k,v in {'artifact_storage_path':str(tmp_path),'knowledge_plane_enabled':True,'large_document_pipeline_enabled':True,'knowledge_selective_context_enabled':True,'knowledge_large_document_auto_process_bytes':32000000}.items():
        monkeypatch.setattr(cfg,k,v,raising=False)
    response=client.post('/api/v2/knowledge',headers=headers(),data={'scope':'PERSONAL','title':'Synthetic R05','classification':'internal'},files={'file':('safe.txt',b'Synthetic safe content.','text/plain')})
    assert response.status_code==200,response.text
    document_id=response.json()['id'];root=f'/api/v2/knowledge/{document_id}'
    process=client.post(f'{root}/process',headers=headers());assert process.status_code==200,process.text
    preview=client.get(f'{root}/content',headers=headers());assert preview.status_code==200,preview.text
    with Testing() as db:
        row=db.get(KnowledgeDocument,document_id);row.classification=classification;db.commit()
    spy=Mock(side_effect=AssertionError('denied storage I/O'))
    for method in ('get','read_range','materialize'):
        monkeypatch.setattr(LocalBlobStorage,method,spy)
    for endpoint in ('structure','content'):
        r=client.get(f'{root}/{endpoint}',headers=headers());assert r.status_code==404,r.text
        assert 'Synthetic safe content' not in r.text
    spy.assert_not_called()

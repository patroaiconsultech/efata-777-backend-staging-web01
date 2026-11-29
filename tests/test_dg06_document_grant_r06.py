from dataclasses import replace
from datetime import timedelta
import sqlite3
import pytest
from sqlalchemy.orm import Session
from sqlalchemy import select
from orkio_v2.models import KnowledgeDocument, ThreadParticipant, NativeSession
from orkio_v2.runtime.contracts import RuntimeRouteFamily, RuntimeChannel
from orkio_v2.services.dg06_document_grant_r06 import DocumentGrantLedger,DENY,MATCH
from orkio_v2.services.knowledge_policy import may_consume_without_document_grants
from test_dg06_verified_approval_r06 import native
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab
from test_dg08_marketplace_verified_r05 import verified

@pytest.fixture
def docs(native):
    n=native;n.x.state.a=replace(n.x.state.a,turn=replace(n.x.state.a.turn,route_family=RuntimeRouteFamily.DIRECT_AGENT))
    with Session(n.x.lab.engine) as db:
        db.add(KnowledgeDocument(id='doc',logical_document_id='logical',tenant_id='tenant',owner_user_id='user',scope='PERSONAL',classification='restricted',status='ACTIVE',title='synthetic',source_filename='test.txt',mime_type='text/plain',size_bytes=1,sha256='a'*64,storage_key='synthetic-key',created_by='user',allowed_purposes=['chat'],version=1));db.commit()
    ledger=DocumentGrantLedger(n.l)
    def approve_both():
        ids=[ledger.request('doc',kind) for kind in ('USER','AGENT')]
        for rid in ids:ledger.approve(rid,'doc')
        return ids
    return n,ledger,approve_both

def test_persisted_intersection_never_runtime_allow(docs):
    n,l,_=docs;assert l.evaluate('doc')==DENY
    user=l.request('doc','USER');l.approve(user,'doc');assert l.evaluate('doc')==DENY
    agent=l.request('doc','AGENT');l.approve(agent,'doc');assert l.evaluate('doc')==MATCH
    assert not may_consume_without_document_grants('restricted')
    assert DocumentGrantLedger(n.l).evaluate('doc')==MATCH
    l.revoke(agent);assert l.evaluate('doc')==DENY
    with sqlite3.connect(n.l.path) as db:
        assert db.execute('SELECT transition FROM approval_event ORDER BY seq').fetchall()==[('DOCUMENT_REQUESTED',),('DOCUMENT_APPROVED',),('DOCUMENT_REQUESTED',),('DOCUMENT_APPROVED',),('DOCUMENT_REVOKED',)]

@pytest.mark.parametrize('field,value',[('version',2),('sha256','b'*64),('classification','confidential'),('status','REVOKED'),('agent_id','other'),('allowed_purposes',['team']),('owner_user_id','approver'),('expires_at','expired')])
def test_metadata_change_invalidates_grants(docs,field,value):
    n,l,approve=docs;approve();assert l.evaluate('doc')==MATCH
    with Session(n.x.lab.engine) as db:
        d=db.get(KnowledgeDocument,'doc');setattr(d,field,n.x.state.now if value=='expired' else value);db.commit()
    assert l.evaluate('doc')==DENY

@pytest.mark.parametrize('mode',['team','realtime','audience','agent','session','wrong_id','no_self_approval'])
def test_identity_and_audience(docs,mode):
    n,l,approve=docs;approve();assert l.evaluate('doc')==MATCH
    if mode=='team':n.x.state.a=replace(n.x.state.a,turn=replace(n.x.state.a.turn,route_family=RuntimeRouteFamily.TEAM))
    if mode=='realtime':n.x.state.a=replace(n.x.state.a,turn=replace(n.x.state.a.turn,channel=RuntimeChannel.REALTIME))
    if mode=='audience':
        with Session(n.x.lab.engine) as db:
            db.add(ThreadParticipant(tenant_id='tenant',thread_id='thread',user_id='approver',history_access='full_thread',active=True));db.commit()
    if mode=='agent':
        with Session(n.x.lab.engine) as db:db.scalar(select(ThreadParticipant)).allowed_agent_ids=['other'];db.commit()
    if mode=='session':
        with Session(n.x.lab.engine) as db:db.get(NativeSession,n.s.hum_id).revoked_at=n.x.state.now;db.commit()
    if mode=='no_self_approval':
        n.s.hum=n.s.req
        with pytest.raises(PermissionError):l.revoke('not-found')
        # Existing approved grants remain until revoked, but new self-approval denied.
        n.s.hum=n.s.req
        with pytest.raises(PermissionError):l.approve('not-found','doc')
        return
    assert l.evaluate('other' if mode=='wrong_id' else 'doc')==DENY

def test_self_approval_on_requested_document(docs):
    n,l,_=docs;rid=l.request('doc','USER');n.s.hum=n.s.req
    with pytest.raises(PermissionError):l.approve(rid,'doc')
    assert l.evaluate('doc')==DENY


def test_even_matching_grants_block_before_content_read(docs):
    from unittest.mock import Mock
    from orkio_v2.services.large_document import canonical_context_for_document,LargeDocumentError
    n,l,approve=docs;approve();assert l.evaluate('doc')==MATCH
    storage=Mock(side_effect=AssertionError('content read'))
    with Session(n.x.lab.engine) as db:
        with pytest.raises(LargeDocumentError) as exc:
            canonical_context_for_document(db,storage=storage,document=db.get(KnowledgeDocument,'doc'),tenant_id='tenant',user_id='user',query='',max_chars=100,top_k=1,agent_id='chair')
        assert exc.value.status_code==403
    assert not storage.mock_calls

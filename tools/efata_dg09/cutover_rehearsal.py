"""EFATA-DG09 R04: synthetic-only blue/green rehearsal on actual R03 ORM.
No external connections, deployment, permissions or production cutover API.
"""
from __future__ import annotations
from contextlib import closing
from dataclasses import dataclass, asdict
from pathlib import Path
import hashlib, json, sqlite3
from sqlalchemy import insert, update
from sqlalchemy.schema import CreateTable, CreateIndex
from sqlalchemy.dialects import postgresql
from alembic.script import ScriptDirectory
from orkio_v2.models import Base
from schema_restore_lab import make_lab, populate, receipt, raw, require, sha, BLOB, STAMP, EXPIRY

HEAD = '016_thread_participant_access_expiry'
SCOPE = 'SYNTHETIC_SQLITE_ONLY'
SECURITY = 'SEC-P0-001_GLOBAL_NOT_PROVEN'

def schema_plan(root: Path):
    """Load revision graph using Alembic; compile PG DDL, do not apply it."""
    script = ScriptDirectory(str(root/'migrations'))
    require(script.get_heads()==[HEAD], 'UNEXPECTED_ALEMBIC_HEAD')
    chain = list(reversed(list(script.walk_revisions())))
    require(len(chain)==16, 'UNEXPECTED_ALEMBIC_LENGTH')
    revs=[]
    for i, r in enumerate(chain):
        require(r.down_revision==(chain[i-1].revision if i else None), 'NONLINEAR_CHAIN')
        revs.append({'revision':r.revision,'parent':r.down_revision,'sha256':sha(Path(r.path).read_bytes())})
    dialect=postgresql.dialect()
    ddl={t.name: [str(CreateTable(t).compile(dialect=dialect))]+sorted(str(CreateIndex(ix).compile(dialect=dialect)) for ix in t.indexes) for t in Base.metadata.sorted_tables}
    return {'head':HEAD,'revisions':revs,'orm_ddl_sha256':{k:sha('\n'.join(v).encode()) for k,v in ddl.items()},'migration_execution':'NOT_RUN','postgresql_runtime':'NOT_RUN'}

def populate_all(engine):
    blobs=populate(engine)
    with engine.begin() as c:
        def add(table, **row): c.execute(insert(Base.metadata.tables[table]).values(**row))
        add('audit_events',id='audit',tenant_id='t1',action='lab',resource_type='lab',outcome='deny')
        add('audit_evidence_records',id='ev',schema_version='1',audit_execution_id='lab-audit',tenant_id='t1',user_id='u1',request_id='r',execution_id='x',capability_id='lab',capability_version='1',environment='lab',deployment_id='none',resolved_agent_id='lab',capability_decision='DENY',status='denied',envelope_json={},evidence_sha256=sha(b'{}'))
        add('evolution_proposals',id='evo',title='Lab',issue_map={},patch_plan={},risk_assessment={},rollback_plan={},smoke_plan={},created_by='u1')
        add('knowledge_storage_cleanup',id='cleanup',tenant_id='t1',knowledge_id='doc',storage_key='lab/orphan',reason='synthetic',status='PENDING')
        add('native_auth_throttles',id='throttle',scope='lab',key_hash=sha(b'lab-throttle'))
        add('voice_catalog_entries',id='voice',provider_key='lab',provider_voice_id='lab',display_name='Lab',provider_model='lab')
        add('access_grant_redemptions',id='grant',grant_jti='lab-grant',tenant_id='t1',user_id='u1')
        add('agent_studio_versions',id='agent',tenant_id='t1',agent_slug='lab',display_name='Lab',canonical_name='Lab',created_by='u1',updated_by='u1',runtime_enabled=False)
        add('agent_voice_assignments',id='assignment',tenant_id='t1',agent_slug='lab',voice_catalog_id='voice',created_by='u1',updated_by='u1')
        add('native_auth_challenges',id='challenge',token_hash=sha(b'lab-challenge'),token_prefix='lab',purpose='lab',user_id='u1',tenant_id='t1',expires_at=EXPIRY,used_at=STAMP)
        add('native_credentials',id='cred',user_id='u1',password_hash='SYNTHETIC_NOT_A_CREDENTIAL')
        add('native_mfa_factors',id='mfa',user_id='u1',encrypted_secret='SYNTHETIC_NOT_A_SECRET')
        add('native_mfa_recovery_codes',id='recovery',user_id='u1',code_hash=sha(b'lab-recovery'))
        add('native_password_resets',id='reset',token_hash=sha(b'lab-reset'),token_prefix='lab',user_id='u1',expires_at=EXPIRY)
        add('native_sessions',id='session',session_hash=sha(b'lab-session'),token_prefix='lab',tenant_id='t1',user_id='u1',expires_at=EXPIRY,revoked_at=STAMP)
        add('platform_invitations',id='pinv',tenant_id='t1',invited_email='lab@example.invalid',token_hash=sha(b'lab-invite'),created_by='u1',expires_at=EXPIRY,state='REVOKED')
        add('platform_invitation_outbox',id='outbox',tenant_id='t1',invitation_id='pinv',generation=1,idempotency_key='lab-outbox')
        add('user_experience_profiles',id='profile',tenant_id='t1',user_id='u1')
        data=b'Lab derived text'; blobs['lab/derived']=data
        add('knowledge_document_derivatives',id='deriv',knowledge_id='doc',tenant_id='t1',storage_key='lab/derived',sha256=sha(data),size_bytes=len(data),status='READY')
        add('knowledge_document_sections',id='section',knowledge_id='doc',derivative_id='deriv',tenant_id='t1',ordinal=1,heading='Lab',byte_start=0,byte_end=len(data))
        add('knowledge_document_chunks',id='chunk',knowledge_id='doc',derivative_id='deriv',section_id='section',tenant_id='t1',ordinal=1,byte_start=0,byte_end=len(data),text_sha256=sha(data))
    return blobs

def capture(engine, blobs):
    with closing(raw(engine)) as conn:
        db=conn.driver_connection
        # Base C02 validates original blob set; derivative checked separately below.
        db.row_factory=sqlite3.Row
        derivatives=list(db.execute('SELECT * FROM knowledge_document_derivatives'))
        originals={r[0] for t in ('attachments','artifacts','knowledge_documents') for r in db.execute(f'SELECT storage_key FROM {t}')}
        baseline=receipt(db,{k:v for k,v in blobs.items() if k in originals})
        schema_rows=[tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        baseline['sqlite_schema_sha256']=sha(json.dumps(schema_rows,separators=(',',':')).encode())
        for r in db.execute('SELECT access_duration_hours FROM thread_invitations'):
            v=r[0]; require(v is None or (type(v) is int and 1<=v<=8760),'INVITATION_DURATION')
        refs=set(originals)
        docs={r['id']:r for r in db.execute('SELECT * FROM knowledge_documents')}
        ds={r['id']:r for r in derivatives}
        sections={r['id']:r for r in db.execute('SELECT * FROM knowledge_document_sections')}
        for d in derivatives:
            require(d['tenant_id']==docs[d['knowledge_id']]['tenant_id'],'DERIVATIVE_TENANT')
            k=d['storage_key']
            if k is not None:
                require(k in blobs and sha(blobs[k])==d['sha256'] and len(blobs[k])==d['size_bytes'],'DERIVATIVE_BLOB'); refs.add(k)
            else: require(d['status']!='READY','READY_WITHOUT_BLOB')
        for t in ('knowledge_document_sections','knowledge_document_chunks'):
            for r in db.execute(f'SELECT * FROM {t}'):
                d=ds[r['derivative_id']]; require((r['tenant_id'],r['knowledge_id'])==(d['tenant_id'],d['knowledge_id']),'DERIVATIVE_SCOPE')
                k=d['storage_key']; require(k in blobs and 0<=r['byte_start']<=r['byte_end']<=len(blobs[k]),'DERIVATIVE_RANGE')
                if t.endswith('sections') and r['parent_section_id'] is not None:
                    parent=sections[r['parent_section_id']]; require(parent['id']!=r['id'] and (parent['knowledge_id'],parent['derivative_id'],parent['tenant_id'])==(r['knowledge_id'],r['derivative_id'],r['tenant_id']) and parent['byte_start']<=r['byte_start']<=r['byte_end']<=parent['byte_end'],'SECTION_PARENT_SCOPE')
                if t.endswith('chunks'):
                    require(sha(blobs[k][r['byte_start']:r['byte_end']])==r['text_sha256'],'CHUNK_HASH')
                    if r['section_id'] is not None:
                        s=sections[r['section_id']]; require((s['knowledge_id'],s['derivative_id'],s['tenant_id'])==(r['knowledge_id'],r['derivative_id'],r['tenant_id']) and s['byte_start']<=r['byte_start']<=r['byte_end']<=s['byte_end'],'CHUNK_SECTION_SCOPE')
        require(refs==set(blobs),'OBJECT_COVERAGE')
        baseline['blob_hashes']={k:sha(v) for k,v in sorted(blobs.items())}
        baseline['scope']=SCOPE; baseline['security_gate']=SECURITY
        return baseline

def copy_db(source, target):
    with closing(raw(source)) as b, closing(raw(target)) as g:
        b.driver_connection.backup(g.driver_connection)

@dataclass(frozen=True)
class CutReceipt:
    watermark: int
    parity_sha256: str
    route: str
    cutover_allowed: bool=False
    scope: str=SCOPE
    security_gate: str=SECURITY

class Rehearsal:
    """Single-process simulated writer fence; not a production locking service."""
    def __init__(self):
        self.blue=make_lab(); self.green=make_lab(); self.blobs=populate_all(self.blue); self.green_blobs={}; self.seq=0; self.frozen=False; self.route='BLUE'; self.restored=None; self.backup=make_lab(); self.backup_blobs={}
    def close(self):
        for e in (self.blue,self.green,self.backup): e.dispose()
    def write(self, body):
        require(not self.frozen and self.route=='BLUE','WRITER_FENCED')
        with self.blue.begin() as c: c.execute(update(Base.metadata.tables['messages']).where(Base.metadata.tables['messages'].c.id=='msg').values(content=body))
        self.seq+=1
    def freeze(self):
        require(self.route=='BLUE' and not self.frozen,'FREEZE_STATE'); self.frozen=True; return self.seq
    def restore(self, watermark):
        require(self.frozen and self.route=='BLUE' and type(watermark) is int and watermark==self.seq,'STALE_WATERMARK')
        self.restored=None
        expected=capture(self.blue,self.blobs)
        copy_db(self.blue,self.backup); self.backup_blobs=dict(self.blobs)
        copy_db(self.backup,self.green); self.green_blobs=dict(self.backup_blobs)
        require(capture(self.green,self.green_blobs)==expected,'PARITY')
        self.restored=(watermark,expected); return expected
    def switch_read_only(self, watermark):
        require(self.frozen and self.route=='BLUE' and self.restored is not None and type(watermark) is int and watermark==self.seq==self.restored[0],'CUTOVER_STATE')
        expected=self.restored[1]
        require(capture(self.blue,self.blobs)==expected==capture(self.green,self.green_blobs),'PARITY_CHANGED')
        self.route='GREEN_READ_ONLY'; return CutReceipt(watermark,sha(json.dumps(expected,sort_keys=True).encode()),self.route)
    def abort_before_switch(self):
        require(self.route=='BLUE' and self.frozen,'ABORT_STATE')
        self.restored=None; self.frozen=False
    def rollback(self):
        require(self.frozen and self.restored is not None,'ROLLBACK_STATE')
        require(capture(self.blue,self.blobs)==self.restored[1],'BLUE_CHANGED')
        self.route='BLUE'; self.frozen=False; self.restored=None

def run():
    lab=Rehearsal()
    try:
        lab.write('synthetic committed before cut'); w=lab.freeze(); p=lab.restore(w); lab.restore(w); cut=lab.switch_read_only(w); lab.rollback()
        require(capture(lab.blue,lab.blobs)==p,'ROLLBACK_PARITY')
        return {'parity':p,'cut_receipt':asdict(cut),'rollback_route':lab.route,'rollback_parity':True,'populated_tables':sum(v>0 for v in p['counts'].values()),'rows':sum(p['counts'].values())}
    finally: lab.close()

if __name__=='__main__':
    print(json.dumps(run(),sort_keys=True,indent=2))

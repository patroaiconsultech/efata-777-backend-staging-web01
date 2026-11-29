"""EFATA-DG09 R03: isolated synthetic restore with actual baseline ORM schema.
No external DB, input data, credentials, provider calls or runtime ACL evaluation.
"""
from __future__ import annotations
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import create_engine, event, insert
from sqlalchemy.pool import StaticPool
from orkio_v2.models import Base

class LabError(ValueError):
    pass

SECURITY_GATE = 'SEC-P0-001_OPEN'
CONTRACT_VERSION = 'DG09_MigrationPlan_ParityReceipt_CutoverDecision_v1_PROPOSED'

def sha(value):
    return hashlib.sha256(value).hexdigest()

def require(condition, code):
    if not condition:
        raise LabError(code)

def make_lab():
    engine = create_engine('sqlite+pysqlite:///:memory:', poolclass=StaticPool)
    @event.listens_for(engine, 'connect')
    def on_connect(db, _):
        db.execute('PRAGMA foreign_keys=ON')
    Base.metadata.create_all(engine)
    return engine

BLOB = b'DG09 synthetic object only'
STAMP = datetime(2026, 1, 1, tzinfo=timezone.utc)
EXPIRY = datetime(2026, 1, 2, tzinfo=timezone.utc)

def populate(engine):
    """Use actual column types/defaults/constraints; all values synthetic."""
    with engine.begin() as conn:
        def add(table, **row):
            conn.execute(insert(Base.metadata.tables[table]).values(**row))
        for i in (1,2,3):
            add('users', id=f'u{i}', external_subject=f'lab-{i}',email=f'u{i}@example.invalid', display_name=f'Lab {i}')
        for i in (1,2):
            add('tenants',id=f't{i}',name=f'Lab {i}')
            add('memberships',id=f'm{i}',tenant_id=f't{i}',user_id=f'u{i}')
            add('threads',id=f'th{i}',tenant_id=f't{i}',created_by=f'u{i}')
        add('thread_participants',id='p1',tenant_id='t1',thread_id='th1',user_id='u1',allowed_agent_ids=None,can_read_messages=None,can_write_messages=False,access_expires_at=EXPIRY,joined_at=STAMP)
        add('thread_participants',id='p2',tenant_id='t2',thread_id='th2',user_id='u2',allowed_agent_ids=[],can_read_messages=False,can_write_messages=True)
        add('thread_participants',id='p3',tenant_id='t1',thread_id='th1',user_id='u3',membership_type='external_guest',allowed_agent_ids=['josue'],can_read_messages=False,active=False,access_expires_at=EXPIRY)
        add('thread_invitations',id='i1',tenant_id='t1',thread_id='th1',invited_email='guest@example.invalid',token_hash='lab-token-hash',token_prefix='lab',created_by='u1',expires_at=EXPIRY,access_duration_hours=24,allowed_agent_ids=[],can_read_messages=False)
        add('messages',id='msg',tenant_id='t1',thread_id='th1',author_type='user',author_id='u1',content='synthetic')
        add('attachments',id='att',tenant_id='t1',thread_id='th1',uploaded_by='u1',filename='lab.txt',mime_type='text/plain',size_bytes=len(BLOB),sha256=sha(BLOB),storage_key='lab/a')
        add('artifacts',id='art',tenant_id='t1',thread_id='th1',created_by='u1',filename='lab.txt',mime_type='text/plain',sha256=sha(BLOB),storage_key='lab/b')
        add('knowledge_documents',id='doc',tenant_id='t1',owner_user_id='u1',scope='PERSONAL',title='Synthetic',source_filename='lab.txt',mime_type='text/plain',size_bytes=len(BLOB),sha256=sha(BLOB),storage_key='lab/c',classification='restricted',allowed_purposes=['chat'],status='REVOKED',created_by='u1',expires_at=EXPIRY)
        add('knowledge_document_selections',id='sel',knowledge_id='doc',tenant_id='t1',user_id='u1',mode='MANUAL')
        for i in (1,2):
            add('billing_wallets',id=f'w{i}',tenant_id=f't{i}',user_id=f'u{i}',balance_usd=Decimal('12.3456'),lifetime_credited_usd=Decimal('12.3456'))
            add('billing_checkouts',id=f'co{i}',tenant_id=f't{i}',user_id=f'u{i}',checkout_kind='topup',item_code='lab',item_name='Lab',payer_email=f'u{i}@example.invalid',payer_name='Lab',callback_success_url='https://example.invalid',provider='synthetic',provider_checkout_id=f'lab-{i}',idempotency_key='lab',status='paid',amount_usd=Decimal('12.3456'))
            add('billing_transactions',id=f'tx{i}',tenant_id=f't{i}',user_id=f'u{i}',checkout_id=f'co{i}',provider='synthetic',external_ref=f'lab-{i}',charge_kind='topup',status='confirmed',amount_original=Decimal('12.3456'),amount_usd=Decimal('12.3456'),created_by=f'u{i}')
            add('billing_entitlements',id=f'e{i}',tenant_id=f't{i}',user_id=f'u{i}',plan_code='lab',plan_name='Lab',checkout_id=f'co{i}')
            add('billing_webhook_events',id=f'wh{i}',tenant_id=f't{i}',user_id=f'u{i}',checkout_id=f'co{i}',provider='synthetic',provider_event_key=f'lab-{i}',event_type='synthetic',payload_sha256=sha(BLOB),status='processed')
            add('billing_wallet_ledger',id=f'l{i}',tenant_id=f't{i}',user_id=f'u{i}',wallet_id=f'w{i}',direction='credit',source='synthetic',idempotency_key='lab',amount_usd=Decimal('12.3456'),balance_after_usd=Decimal('12.3456'),related_checkout_id=f'co{i}',related_tx_id=f'tx{i}',created_by=f'u{i}')
    return {'lab/a': BLOB, 'lab/b': BLOB, 'lab/c': BLOB}

def raw(engine):
    return engine.raw_connection()

def read_tables(db):
    db.row_factory = sqlite3.Row
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    require(names == set(Base.metadata.tables), 'SCHEMA_COVERAGE')
    return {name: [dict(r) for r in db.execute(f'SELECT * FROM "{name}" ORDER BY id')] for name in sorted(names)}

def validate(db, blobs):
    require(db.execute('PRAGMA foreign_keys').fetchone()[0] == 1, 'FK_DISABLED')
    require(not db.execute('PRAGMA foreign_key_check').fetchall(), 'FK_VIOLATION')
    require(db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok', 'DB_INTEGRITY')
    rows = read_tables(db)
    idx = {n:{r['id']:r for r in items} for n,items in rows.items()}
    members = {(r['tenant_id'],r['user_id']) for r in rows['memberships']}
    for name in ('thread_participants','thread_invitations','messages','attachments','artifacts'):
        for r in rows[name]:
            thread = idx['threads'].get(r['thread_id'])
            require(thread and thread['tenant_id']==r['tenant_id'], 'THREAD_TENANT_MISMATCH')
            if name=='thread_participants':
                require(r['membership_type'] in ('tenant_member','external_guest'), 'UNKNOWN_MEMBERSHIP_TYPE')
                if r['membership_type']=='tenant_member':
                    require((r['tenant_id'],r['user_id']) in members, 'PARTICIPANT_MEMBERSHIP')
    for name in ('billing_wallet_ledger','billing_transactions','billing_entitlements','billing_webhook_events'):
        for r in rows[name]:
            for field,table in (('wallet_id','billing_wallets'),('checkout_id','billing_checkouts'),('related_checkout_id','billing_checkouts'),('related_tx_id','billing_transactions')):
                if r.get(field) is not None:
                    ref = idx[table].get(r[field])
                    require(ref and (ref['tenant_id'],ref['user_id'])==(r['tenant_id'],r['user_id']), 'BILLING_ACTOR_MISMATCH')
    for r in rows['knowledge_document_selections']:
        doc=idx['knowledge_documents'][r['knowledge_id']]
        require(doc['tenant_id'] in (None,r['tenant_id']), 'DOCUMENT_TENANT_MISMATCH')
        if doc['scope']=='PERSONAL':
            require(doc['owner_user_id']==r['user_id'], 'DOCUMENT_OWNER_MISMATCH')
    keys=set()
    for name in ('attachments','artifacts','knowledge_documents'):
        for r in rows[name]:
            key=r['storage_key']; keys.add(key)
            require(key in blobs and sha(blobs[key])==r['sha256'], 'BLOB_HASH_MISMATCH')
            if 'size_bytes' in r: require(len(blobs[key])==r['size_bytes'], 'BLOB_SIZE_MISMATCH')
    require(keys==set(blobs), 'BLOB_COVERAGE')
    return rows

def receipt(db, blobs):
    rows=validate(db,blobs)
    # Raw SQLite representations preserve SQL NULL vs JSON null vs [] in this lab.
    def digest(obj): return sha(json.dumps(obj,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    return {'contract':CONTRACT_VERSION,'scope':'SYNTHETIC_ORM_SQLITE_ONLY','counts':{n:len(rs) for n,rs in rows.items()},'table_hashes':{n:digest(rs) for n,rs in rows.items()},'blob_hashes':{k:sha(v) for k,v in sorted(blobs.items())},'security_gate':SECURITY_GATE,'cutover_allowed':False}

def run():
    blue=make_lab(); green=make_lab()
    try:
        blobs=populate(blue)
        with closing(raw(blue)) as b, closing(raw(green)) as g, closing(sqlite3.connect(':memory:')) as backup:
            expected=receipt(b.driver_connection,blobs)
            b.driver_connection.backup(backup)
            backup.backup(g.driver_connection)
            restored=receipt(g.driver_connection,dict(blobs))
            require(restored==expected,'RESTORE_PARITY')
            # Replay only into the same disposable Green; no row-level online import claimed.
            backup.backup(g.driver_connection)
            require(receipt(g.driver_connection,dict(blobs))==expected,'REPLAY_PARITY')
            return {**expected,'restore_parity':True,'replay_parity':True,'rows':sum(expected['counts'].values()),'populated_tables':sum(v>0 for v in expected['counts'].values())}
    finally:
        blue.dispose();green.dispose()

if __name__=='__main__':
    print(json.dumps(run(),indent=2,sort_keys=True))

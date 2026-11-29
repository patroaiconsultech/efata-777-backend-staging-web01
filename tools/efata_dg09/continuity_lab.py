"""EFATA-DG09 C01: isolated synthetic continuity rehearsal, not a DB migrator.
No network, environment credentials, file inputs, application imports or production adapter.
"""
from __future__ import annotations
import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy

TABLES = ('tenants', 'users', 'memberships', 'threads', 'thread_participants',
          'messages', 'attachments', 'artifacts', 'billing_transactions')
ACL_FIELDS = ('thread_role', 'membership_type', 'history_access', 'allowed_agent_ids',
              'can_read_messages', 'can_write_messages', 'can_view_attachments',
              'can_download_artifacts', 'can_upload_files', 'can_generate_artifacts',
              'active', 'joined_at', 'access_expires_at')

class ContinuityError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, code):
    if not condition:
        raise ContinuityError(code)


def fixture():
    blob = b'EFATA-DG09 synthetic attachment'
    acl = dict(thread_role='participant', membership_type='tenant_member', history_access='from_join',
               allowed_agent_ids=None, can_read_messages=None, can_write_messages=False,
               can_view_attachments=False, can_download_artifacts=False, can_upload_files=False,
               can_generate_artifacts=False, active=True, joined_at='2026-01-01T00:00:00Z',
               access_expires_at='2026-01-02T00:00:00Z')
    rows = {
        'tenants': [{'id':'t1'}, {'id':'t2'}],
        'users': [{'id':'u1'}, {'id':'u2'}],
        'memberships': [{'id':'mb1','tenant_id':'t1','user_id':'u1','active':True,'role':'member'},
                        {'id':'mb2','tenant_id':'t2','user_id':'u2','active':True,'role':'member'}],
        'threads': [{'id':'th1','tenant_id':'t1','created_by':'u1'}, {'id':'th2','tenant_id':'t2','created_by':'u2'}],
        'thread_participants': [{'id':'p1','tenant_id':'t1','thread_id':'th1','user_id':'u1', **acl}],
        'messages': [{'id':'m1','tenant_id':'t1','thread_id':'th1','author_type':'user','author_id':'u1','content':'synthetic'}],
        'attachments': [{'id':'at1','tenant_id':'t1','thread_id':'th1','uploaded_by':'u1','storage_key':'synthetic/a','sha256':digest(blob),'size_bytes':len(blob)}],
        'artifacts': [{'id':'ar1','tenant_id':'t1','thread_id':'th1','created_by':'u1','storage_key':'synthetic/b','sha256':digest(blob),'version':1}],
        'billing_transactions': [{'id':'tx1','tenant_id':'t1','user_id':'u1','provider':'synthetic','external_ref':'ref1','status':'confirmed','charge_kind':'one_off','amount_original':'12.3400','amount_usd':'12.3400','normalized_mrr_usd':'0.0000','currency':'USD'}],
    }
    return rows, {'synthetic/a':blob,'synthetic/b':blob}


def validate(rows, blobs):
    require(set(rows) == set(TABLES), 'TABLE_COVERAGE')
    idx = {}
    for name in TABLES:
        idx[name] = {}
        for row in rows[name]:
            key = row.get('id')
            require(isinstance(key, str) and bool(key) and key not in idx[name], 'INVALID_OR_DUPLICATE_ID')
            idx[name][key] = row
    def unique(name, fields):
        keys = [tuple(r[f] for f in fields) for r in rows[name]]
        require(len(set(keys)) == len(keys), 'DUPLICATE_BUSINESS_KEY')
    unique('memberships', ('tenant_id','user_id'))
    unique('thread_participants', ('thread_id','user_id'))
    unique('billing_transactions', ('provider','external_ref','status','charge_kind'))
    members = {(r['tenant_id'],r['user_id']) for r in rows['memberships']}
    for name in TABLES[2:]:
        for r in rows[name]:
            tenant = r['tenant_id']
            require(tenant in idx['tenants'], 'TENANT_ORPHAN')
            if 'thread_id' in r:
                thread = idx['threads'].get(r['thread_id'])
                require(thread is not None and thread['tenant_id'] == tenant, 'THREAD_TENANT_MISMATCH')
            for field in ('user_id','created_by','uploaded_by'):
                if field in r:
                    require(r[field] in idx['users'], 'USER_ORPHAN')
            if name == 'threads':
                require((tenant,r['created_by']) in members, 'THREAD_OWNER_MEMBERSHIP')
            if name == 'thread_participants':
                require(all(k in r for k in ACL_FIELDS), 'ACL_FIELD_MISSING')
                # External collaborator authorization is intentionally outside this fixture.
                require(r['membership_type'] == 'tenant_member', 'EXTERNAL_ACL_NOT_MODELED')
                require((tenant,r['user_id']) in members, 'PARTICIPANT_MEMBERSHIP')
            if name == 'messages' and r['author_type'] == 'user':
                require(r['author_id'] in idx['users'], 'MESSAGE_AUTHOR_ORPHAN')
    keys = []
    for name in ('attachments','artifacts'):
        for r in rows[name]:
            key = r['storage_key']; keys.append(key)
            require(key in blobs and digest(blobs[key]) == r['sha256'], 'BLOB_MISSING_OR_HASH_MISMATCH')
            if name == 'attachments':
                require(len(blobs[key]) == r['size_bytes'], 'BLOB_SIZE_MISMATCH')
    require(len(keys) == len(set(keys)) and set(keys) == set(blobs), 'BLOB_COVERAGE')


def open_lab():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE records (entity TEXT, id TEXT, payload TEXT NOT NULL, PRIMARY KEY(entity,id))')
    db.execute('CREATE TABLE blobs (key TEXT PRIMARY KEY, payload BLOB NOT NULL)')
    return db


def snapshot(db):
    rows = {name: [] for name in TABLES}
    for entity, _, payload in db.execute('SELECT entity,id,payload FROM records ORDER BY entity,id'):
        require(entity in rows, 'UNKNOWN_TARGET_ENTITY')
        rows[entity].append(json.loads(payload))
    return rows, dict(db.execute('SELECT key,payload FROM blobs'))


def fingerprint(rows, blobs):
    validate(rows, blobs)
    return {'counts': {n:len(rows[n]) for n in TABLES},
            'records_sha256':digest(canonical({n:sorted(rows[n],key=lambda r:r['id']) for n in TABLES}).encode()),
            'blobs_sha256':digest(canonical({k:digest(v) for k,v in blobs.items()}).encode())}


def transfer(rows, blobs, db):
    """Copy immutable fixture rows atomically; reject conflicting or extra target data."""
    expected = fingerprint(rows, blobs)
    inserted = 0
    with db:
        for name in TABLES:
            for row in rows[name]:
                encoded = canonical(row)
                prior = db.execute('SELECT payload FROM records WHERE entity=? AND id=?',(name,row['id'])).fetchone()
                if prior is None:
                    db.execute('INSERT INTO records VALUES (?,?,?)',(name,row['id'],encoded)); inserted += 1
                else:
                    require(prior[0] == encoded, 'TARGET_ROW_CONFLICT')
        for key, data in blobs.items():
            prior = db.execute('SELECT payload FROM blobs WHERE key=?',(key,)).fetchone()
            if prior is None:
                db.execute('INSERT INTO blobs VALUES (?,?)',(key,data))
            else:
                require(prior[0] == data, 'TARGET_BLOB_CONFLICT')
        require(fingerprint(*snapshot(db)) == expected, 'PARITY_FAILED')
    return inserted


def run():
    rows, blobs = fixture()
    expected = fingerprint(rows, blobs)
    with closing(open_lab()) as green, closing(sqlite3.connect(':memory:')) as backup, closing(sqlite3.connect(':memory:')) as restored:
        first = transfer(rows, blobs, green)
        second = transfer(rows, blobs, green)
        require(first == sum(expected['counts'].values()) and second == 0, 'RERUN_FAILED')
        green.backup(backup)
        green.execute('DELETE FROM records'); green.commit()  # ephemeral target only
        backup.backup(restored)
        require(fingerprint(*snapshot(restored)) == expected, 'RESTORE_PARITY_FAILED')
        return {'scope':'SYNTHETIC_SQLITE_ONLY','status':'PASS','first_inserted':first,'rerun_inserted':second,'restored':True, **expected}


if __name__ == '__main__':
    print(json.dumps(run(), indent=2, sort_keys=True))

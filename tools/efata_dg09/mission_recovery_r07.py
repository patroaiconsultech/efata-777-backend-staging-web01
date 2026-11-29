"""DG09 R08. Disposable, sequential SQLite continuity rehearsal only.

Uses DG02 MissionStore without extending runtime authorization. The artifact
registry is a lab fixture, not a DG03 production persistence contract.
No caller-supplied database paths, remote connections or execution permission.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from orkio_v2.runtime.mission_store_lab import MissionStore


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode()


# Exact SQLite catalog of DG02 R07 V2 + DG09 artifact registry. Includes
# implicit indexes and DDL (including constraints), not just table names.
# Pinned against the verified R07 V2 source, never learned from an input DB.
SCHEMA_VERSION = 'MissionStore.R07_V2+DG09.artifact.v1'
SCHEMA_SHA256 = '214f5e241b2c4f2f145c3033f73ba575b3ead2c63ff6601d3407050e2d23fd7c'


class ParityError(RuntimeError):
    pass


class MissionRecoveryLab:
    """Owns all databases in a temporary directory; no concurrent writers allowed.

    A retained gateway is required by the R06 MissionStore consumer API. A new
    gateway must reauthorize; backup data is never a grant. Blue stays unchanged.
    """
    def __init__(self, *, gateway, authority, dispatch_authority=None):
        self._temporary = TemporaryDirectory(prefix='efata-dg09-r07-')
        self.root = Path(self._temporary.name)
        self.gateway, self.authority = gateway, authority
        self.dispatch_authority = dispatch_authority
        self.blue = self.root / 'blue.sqlite'
        self.snapshot = self.root / 'snapshot.sqlite'
        self.green = self.root / 'green.sqlite'
        self.blue_store = MissionStore(self.blue, gateway=gateway, authority=authority,
                                       dispatch_authority=dispatch_authority)
        with closing(sqlite3.connect(self.blue)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('''CREATE TABLE lab_artifact(
                task_id TEXT PRIMARY KEY REFERENCES task(id),
                content BLOB NOT NULL, sha256 TEXT NOT NULL)''')
        self._seal = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._temporary.cleanup()

    def _owned(self, path):
        if path not in (self.blue, self.snapshot, self.green) or path.is_symlink():
            raise ParityError('unowned database')
        return path

    def _read(self, path):
        return sqlite3.connect(self._owned(path).as_uri() + '?mode=ro', uri=True)

    def _clone(self, source, target):
        self._owned(target)
        if target.exists():
            raise ParityError('clone target exists')
        with closing(self._read(source)) as src, closing(sqlite3.connect(target)) as dst:
            src.backup(dst)

    def attach(self, request, journey_id, task_id, content):
        """Store only a bounded synthetic byte fixture against an admitted task."""
        if self._seal is not None:
            raise ParityError('blue snapshot already sealed')
        if type(content) is not bytes or not 0 < len(content) <= 65536:
            raise ValueError('invalid fixture')
        items = self.blue_store.pending(request, journey_id)
        if task_id not in {i.task.task_id for i in items}:
            raise PermissionError('task unavailable')
        with closing(sqlite3.connect(self.blue)) as db, db:
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT content,sha256 FROM lab_artifact WHERE task_id=?', (task_id,)).fetchone()
            record = (content, digest(content))
            if old is not None and old != record:
                raise ParityError('artifact replay conflict')
            if old is None:
                db.execute('INSERT INTO lab_artifact VALUES(?,?,?)', (task_id, *record))
            return record[1]

    def parity(self, path):
        """Read-only logical receipt for the known lab schema, never an auth token."""
        with closing(self._read(path)) as db:
            db.execute('BEGIN')
            if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or db.execute('PRAGMA foreign_key_check').fetchall():
                raise ParityError('database integrity')
            # Consistent read transaction; never use a schema hash supplied by the DB.
            schema = db.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
            if digest(canonical(schema)) != SCHEMA_SHA256:
                raise ParityError('unexpected schema: catalog hash mismatch')
            missions = db.execute('SELECT id,scope,proposal,plan,cancelled FROM mission ORDER BY id').fetchall()
            tasks = db.execute('SELECT id,mission_id,agent,capability,seq FROM task ORDER BY id').fetchall()
            artifacts = db.execute('SELECT task_id,content,sha256 FROM lab_artifact ORDER BY task_id').fetchall()
            dispatch = db.execute('SELECT task_id,approval_id,approver_id,payload_sha256 FROM dispatch_receipt ORDER BY task_id').fetchall()
        tenants = {}
        for mid, scope, *_ in missions:
            identity = json.loads(scope)
            tenant = identity.get('tenant_id')
            if type(tenant) is not str or not tenant:
                raise ParityError('missing tenant')
            tenants[mid] = tenant
        task_tenants = {t[0]: tenants[t[1]] for t in tasks}
        hashes = []
        for task_id, content, checksum in artifacts:
            if digest(content) != checksum:
                raise ParityError('artifact checksum mismatch')
            hashes.append([task_id, checksum, len(content)])
        # Validate the historical receipt's binding without treating it as a live
        # grant. DG02 computes this digest from server-owned scope and assignment.
        mission_rows = {r[0]: r for r in missions}
        task_rows = {r[0]: r for r in tasks}
        for task_id, approval_id, approver_id, payload_sha256 in dispatch:
            if type(task_id) is not str or task_id not in task_rows:
                raise ParityError('dispatch receipt task mismatch')
            _, mid, agent, capability, _ = task_rows[task_id]
            _, scope, proposal, _, _ = mission_rows[mid]
            identity = json.loads(scope)
            expected_fields = {'tenant_id', 'user_id', 'thread_id', 'owner_agent_id',
                               'execution_id', 'correlation_id'}
            if (not isinstance(identity, dict) or set(identity) != expected_fields
                    or not all(type(v) is str and v.strip() for v in identity.values())
                    or not all(type(v) is str and v.strip() for v in (approval_id, approver_id))
                    or approver_id == identity['user_id']):
                raise ParityError('dispatch receipt identity mismatch')
            expected = digest(canonical(['MissionTask.v1', dict(identity, mission_id=mid),
                                         {'task_id': task_id, 'agent_id': agent, 'capability': capability},
                                         proposal]))
            if payload_sha256 != expected:
                raise ParityError('dispatch receipt payload mismatch')
        entries = {'mission': missions, 'task': tasks, 'lab_artifact': hashes,
                   'dispatch_receipt': dispatch}
        result = {'schema_version': SCHEMA_VERSION, 'schema_sha256': SCHEMA_SHA256,
                  'tables': {}, 'tenants': {},
                  'artifact_checksums': hashes, 'execution_allowed': False,
                  'evidence_class': 'SQLITE_SYNTHETIC_LAB_ONLY'}
        for table, rows in entries.items():
            result['tables'][table] = {'count': len(rows), 'sha256': digest(canonical(rows))}
            for tenant in sorted(set(tenants.values())):
                selected = [r for r in rows if (tenants[r[0]] if table == 'mission' else task_tenants[r[0]]) == tenant]
                result['tenants'].setdefault(tenant, {})[table] = {'count': len(selected), 'sha256': digest(canonical(selected))}
        return result

    def seal(self):
        if self._seal is not None:
            raise ParityError('snapshot already sealed')
        before = self.parity(self.blue)
        self._clone(self.blue, self.snapshot)
        after = self.parity(self.snapshot)
        if before != after or before != self.parity(self.blue):
            raise ParityError('snapshot parity mismatch')
        self._seal = (canonical(before), digest(self.snapshot.read_bytes()))
        return before

    def restore(self):
        if self._seal is None:
            raise ParityError('snapshot not sealed')
        manifest, snapshot_sha = self._seal
        if digest(self.snapshot.read_bytes()) != snapshot_sha or canonical(self.parity(self.blue)) != manifest:
            raise ParityError('snapshot or blue changed')
        self._clone(self.snapshot, self.green)
        if canonical(self.parity(self.green)) != manifest:
            self.green.unlink()
            raise ParityError('restore parity mismatch')
        return MissionStore(self.green, gateway=self.gateway, authority=self.authority,
                            dispatch_authority=self.dispatch_authority)

    def rollback(self):
        if self._seal is None or not self.green.exists():
            raise ParityError('no restored green')
        if canonical(self.parity(self.blue)) != self._seal[0]:
            raise ParityError('blue changed; rollback denied')
        self._owned(self.green).unlink()
        return self.parity(self.blue)

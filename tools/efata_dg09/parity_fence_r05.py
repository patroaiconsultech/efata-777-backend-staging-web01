"""EFATA-DG09 R05: synthetic parity receipts and durable SQLite fence rehearsal.
Not a migration service, IAM, WAL/LSN or authorization to cut over.
"""
from __future__ import annotations
from contextlib import closing, contextmanager
from dataclasses import dataclass, asdict
from pathlib import Path
import hashlib, json, sqlite3, shutil, importlib.util, subprocess
from cutover_rehearsal import capture
from schema_restore_lab import raw, read_tables, require

VERSION = 'MigrationParityReceipt.v1'
SCOPE = 'LAB_ONLY_SYNTHETIC_SQLITE'
GATE = 'SEC-P0-001_GLOBAL_NOT_PROVEN'
PARENT = '8c6ef44302434ba0210fa185edc6ce538afbfb581140fad262bdce08c5293e94'

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()

@dataclass(frozen=True)
class MigrationParityReceipt:
    source_sha256: str
    schema_sha256: str
    table_hashes: dict
    tenant_hashes: dict
    blob_hashes: dict
    global_hashes: dict
    contract: str = VERSION
    scope: str = SCOPE
    security_gate: str = GATE
    cutover_allowed: bool = False


def tenant_receipt(engine, blobs):
    """Trusted lab invocation. Group actual ORM rows; no inference of ACL from owner.
    Global/unscoped data remain explicitly separate, never exposed to tenants.
    Caller must quiesce synthetic writers for both capture and read_tables.
    """
    base = capture(engine, blobs)
    with closing(raw(engine)) as conn:
        rows = read_tables(conn.driver_connection)
    tenants = {r['id'] for r in rows['tenants']}
    grouped = {t: {} for t in tenants}
    global_rows = {}
    for name, values in rows.items():
        for row in values:
            tenant = row['id'] if name == 'tenants' else row.get('tenant_id')
            if tenant is None:
                global_rows.setdefault(name, []).append(row)
                continue
            require(tenant in tenants, 'UNKNOWN_TENANT')
            grouped[tenant].setdefault(name, []).append(row)
    # Bind blob digest to every referencing table/id and tenant rather than dedup by content.
    # Multiple references remain distinct. No raw bytes or row values leave the receipt.
    refs = {t: [] for t in tenants}; global_refs = []
    for name in ('attachments','artifacts','knowledge_documents','knowledge_document_derivatives'):
        for row in rows[name]:
            key = row.get('storage_key')
            if key is None: continue
            ref = [name, row['id'], key, base['blob_hashes'][key]]
            tenant = row.get('tenant_id')
            (global_refs if tenant is None else refs[tenant]).append(ref)
    return MigrationParityReceipt(PARENT, base['sqlite_schema_sha256'], base['table_hashes'],
        {t: {'tables': {n: {'count':len(v),'sha256':digest(v)} for n,v in sorted(g.items())},
             'blob_binding_sha256':digest(sorted(refs[t]))} for t,g in sorted(grouped.items())},
        base['blob_hashes'], {'tables':{n:{'count':len(v),'sha256':digest(v)} for n,v in sorted(global_rows.items())},
                            'blob_binding_sha256':digest(sorted(global_refs))})


def verify_parity(source, target):
    require(type(source) is MigrationParityReceipt and type(target) is MigrationParityReceipt, 'RECEIPT_TYPE')
    require(source.scope == target.scope == SCOPE and source.contract == target.contract == VERSION and
            source.source_sha256 == target.source_sha256 == PARENT and source.security_gate == target.security_gate == GATE and
            source.cutover_allowed is False and target.cutover_allowed is False, 'RECEIPT_SCOPE')
    require(source == target, 'TENANT_PARITY_MISMATCH')
    return digest(asdict(source))

class FenceLab:
    """Disposable file DB: all simulated writes and epoch changes use BEGIN IMMEDIATE.
    Epoch survives restart; never bridges to the actual app or another store.
    """
    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS fence (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, seq INTEGER NOT NULL, route TEXT NOT NULL CHECK(route IN ('BLUE','FROZEN','GREEN_READ_ONLY')))")
            db.execute("INSERT OR IGNORE INTO fence VALUES (1,1,0,'BLUE')")
            db.execute('CREATE TABLE IF NOT EXISTS lab_commits (seq INTEGER PRIMARY KEY, payload TEXT NOT NULL)')
    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback(); raise
    @staticmethod
    def _state(db):
        return db.execute('SELECT epoch,seq,route FROM fence WHERE id=1').fetchone()
    def state(self):
        with self.transaction() as db: return self._state(db)
    def write(self, epoch, payload):
        require(type(epoch) is int and isinstance(payload,str), 'BAD_WRITE')
        with self.transaction() as db:
            e,s,r=self._state(db)
            require(e==epoch and r=='BLUE','STALE_OR_FROZEN')
            db.execute('INSERT INTO lab_commits VALUES (?,?)',(s+1,payload))
            db.execute('UPDATE fence SET seq=? WHERE id=1',(s+1,))
            return s+1
    def freeze(self, epoch):
        with self.transaction() as db:
            e,s,r=self._state(db)
            require(type(epoch) is int and e==epoch and r=='BLUE','FREEZE_STATE')
            db.execute("UPDATE fence SET epoch=epoch+1,route='FROZEN' WHERE id=1")
            return (e+1,s)
    def switch_read_only(self, watermark, source, target):
        verify_parity(source,target)
        with self.transaction() as db:
            e,s,r=self._state(db)
            require(type(watermark) is tuple and len(watermark)==2 and all(type(x) is int for x in watermark) and watermark==(e,s) and r=='FROZEN','STALE_WATERMARK')
            db.execute("UPDATE fence SET route='GREEN_READ_ONLY' WHERE id=1")
            return {'epoch':e,'seq':s,'route':'GREEN_READ_ONLY','cutover_allowed':False,'scope':SCOPE}
    def rollback(self, watermark, blue_before, blue_now):
        verify_parity(blue_before,blue_now)
        with self.transaction() as db:
            e,s,r=self._state(db)
            require(type(watermark) is tuple and len(watermark)==2 and all(type(x) is int for x in watermark) and watermark==(e,s) and r in ('FROZEN','GREEN_READ_ONLY'),'ROLLBACK_STATE')
            db.execute("UPDATE fence SET epoch=epoch+1,route='BLUE' WHERE id=1")
            return e+1


def pg_preflight():
    """Capability probe only; never connect to any database or read env secrets."""
    bindir = None
    if shutil.which('pg_config'):
        result = subprocess.run(['pg_config','--bindir'],capture_output=True,text=True,timeout=5,check=False)
        if result.returncode==0: bindir=Path(result.stdout.strip())
    names=('postgres','initdb','pg_ctl','psql','pg_dump','pg_restore','createdb')
    binaries={n: bool(shutil.which(n) or (bindir and (bindir/n).is_file())) for n in names}
    driver={n:importlib.util.find_spec(n) is not None for n in ('psycopg','psycopg2')}
    ready=all(binaries.values()) and any(driver.values())
    return {'binaries':binaries,'drivers':driver,'status':'PREREQUISITES_PRESENT_NOT_RUN' if ready else 'BLOCKED_MISSING_LOCAL_PG','migrations':'NOT_RUN','dump_restore':'NOT_RUN','production':'DENY'}

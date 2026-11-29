"""Pinned SQLite DDL shared by DG02 and the DG09 recovery reader."""
import hashlib
import json

SCHEMA_VERSION = "MissionStore.SQLite.v1"
DDL = (
    """CREATE TABLE IF NOT EXISTS mission(
                id TEXT PRIMARY KEY, scope TEXT UNIQUE NOT NULL, proposal TEXT NOT NULL,
                plan TEXT NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS task(
                id TEXT PRIMARY KEY, mission_id TEXT NOT NULL REFERENCES mission(id),
                agent TEXT NOT NULL, capability TEXT NOT NULL, seq INTEGER NOT NULL,
                UNIQUE(mission_id, agent), UNIQUE(mission_id, seq))""",
    """CREATE TABLE IF NOT EXISTS dispatch_receipt(
                task_id TEXT PRIMARY KEY REFERENCES task(id),
                approval_id TEXT NOT NULL UNIQUE, approver_id TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL)""",
)


def schema_digest(db):
    """Canonical digest used by DG09 for ordered (name, sql) table pairs.

    Require the caller to pin the expected digest including its own lab_artifact
    extension. Reject other user-defined objects; implicit constraint indexes
    are already represented in their table DDL.
    """
    extra = db.execute("SELECT 1 FROM main.sqlite_schema WHERE type != 'table' "
                       "AND NOT (type='index' AND sql IS NULL) LIMIT 1").fetchone()
    if extra:
        raise ValueError("unexpected SQLite object")
    tables = db.execute("SELECT name,sql FROM main.sqlite_schema "
                        "WHERE type='table' ORDER BY name")
    payload = json.dumps([tuple(row) for row in tables], separators=(',', ':')).encode()
    return hashlib.sha256(payload).hexdigest()


def require_schema(db, expected_sha256):
    """Pass a trusted release constant, never a digest from the database under test."""
    if schema_digest(db) != expected_sha256:
        raise ValueError("mission schema mismatch")

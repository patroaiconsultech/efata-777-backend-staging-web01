"""EFATA-DG06 R05: persistent, internal laboratory approval producer.

No HTTP binding, no production schema, no executor authority. Identity and
assignment ports MUST be composed from authenticated server adapters, never
request/model/voice inputs. SQLite serialization covers this ledger only;
canonical IAM and execution are not in its transaction. G1 is unratified.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from .authorization import resolve_provisioned_roles
from .thread_access_policy import require_thread_access, require_message_read
from .thread_agent_grants import require_agents_allowed
from .dg08_marketplace_quota import Binding, GrantSnapshot
from .dg08_marketplace_preflight import _valid
from .dg08_marketplace_server import ServerAssignment
from ..auth import Principal
from ..runtime.mission_lab import Mission

POLICY = 'dg06.approval.v1-lab-unratified'
MAX_TTL = timedelta(minutes=5)
ID = re.compile(r'[A-Za-z0-9._:-]{1,160}', re.ASCII)
DIGEST = re.compile(r'[0-9a-f]{64}', re.ASCII)

@dataclass(frozen=True, slots=True)
class Intent:
    binding: Binding
    kind: str
    payload_sha256: str
    fence: int

@dataclass(frozen=True, slots=True)
class ExecutionApproval:
    approval_id: str
    intent_sha256: str
    approver_id: str
    expires_at: datetime
    policy_version: str = POLICY

    @property
    def execution_allowed(self):
        return False  # consumer/runtime acceptance must be independently ratified


def fingerprint(intent):
    if type(intent) is not Intent or type(intent.binding) is not Binding:
        raise PermissionError('INVALID_INTENT')
    b = intent.binding; c = b.candidate
    ids = (b.tenant_id,b.user_id,b.thread_id,b.execution_id,b.correlation_id,b.mission_id,b.task_id,b.agent_id)
    if (not all(type(v) is str and ID.fullmatch(v) for v in ids) or not _valid(c)
        or type(intent.payload_sha256) is not str or not DIGEST.fullmatch(intent.payload_sha256)
        or type(intent.fence) is not int or not 0 < intent.fence < 2**63
        or intent.kind not in ('execution','marketplace') or c.scopes != frozenset({'catalog.read'})):
        raise PermissionError('SCOPE_DENIED')
    # Both kinds remain bounded to the inert catalog lab capability. No generic tools.
    raw = json.dumps([POLICY,*ids,c.plugin_id,c.version,c.artifact_sha256,sorted(c.scopes),intent.kind,intent.payload_sha256,intent.fence], separators=(',',':'),ensure_ascii=True)
    return sha256(raw.encode()).hexdigest()


class ApprovalLedger:
    def __init__(self, path: Path, *, session_factory, settings, assignment_port,
                 human_port, fence_port, approvers: frozenset[tuple[str,str]],
                 clock=lambda: datetime.now(timezone.utc), lab_only=False):
        if lab_only is not True or not isinstance(path,Path) or not path.is_absolute() or path.suffix != '.sqlite3':
            raise PermissionError('LAB_ONLY')
        self.path=path; self.sessions=session_factory; self.settings=settings
        self.assignment=assignment_port; self.human=human_port; self.fence=fence_port
        self.approvers=frozenset(approvers); self.clock=clock
        with self._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS approval (
              id TEXT PRIMARY KEY, digest TEXT NOT NULL, tenant TEXT NOT NULL,
              requester TEXT NOT NULL, requester_subject TEXT NOT NULL,
              approver TEXT, approver_subject TEXT, state TEXT NOT NULL,
              expires REAL NOT NULL, kind TEXT NOT NULL,
              CHECK(state IN ('REQUESTED','APPROVED','REVOKED')))''')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS one_live_digest ON approval(digest) WHERE state != \'REVOKED\'')

    @contextmanager
    def _tx(self):
        db=sqlite3.connect(self.path,timeout=5,isolation_level=None)
        db.row_factory=sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE'); yield db; db.commit()
        except BaseException:
            db.rollback(); raise
        finally: db.close()

    def _now(self):
        now=self.clock()
        if not isinstance(now,datetime) or now.utcoffset() is None: raise PermissionError('CLOCK_DENIED')
        return now

    def _roles(self, db, p):
        if type(p) is not Principal: raise PermissionError('IDENTITY_DENIED')
        return resolve_provisioned_roles(db,tenant_id=p.tenant_id,user_id=p.user_id,external_subject=p.external_subject,settings=self.settings)

    def _assignment(self, intent):
        fingerprint(intent)
        a=self.assignment(); b=intent.binding
        if type(a) is not ServerAssignment: raise PermissionError('ASSIGNMENT_DENIED')
        p,t,m,k=a.principal,a.turn,a.mission,a.task
        fence=self.fence(b)
        if ((p.tenant_id,p.user_id)!=(b.tenant_id,b.user_id) or
            (t.tenant_id,t.user_id,t.thread_id,t.execution_id,t.request_id,t.turn_owner_agent_id)!=(b.tenant_id,b.user_id,b.thread_id,b.execution_id,b.correlation_id,b.agent_id) or
            m!=Mission(b.mission_id,b.tenant_id,b.user_id,b.thread_id,b.agent_id,b.execution_id,b.correlation_id) or
            (k.task_id,k.agent_id,k.capability)!=(b.task_id,b.agent_id,b.candidate.plugin_id) or
            t.ownership_locked is not True or t.execution_allowed is not True or
            type(fence) is not int or fence!=intent.fence):
            raise PermissionError('ASSIGNMENT_DENIED')
        with self.sessions() as db:
            self._roles(db,p)
            member=require_thread_access(db,thread_id=b.thread_id,tenant_id=b.tenant_id,user_id=b.user_id,require_write=True).participant
            require_message_read(member); require_agents_allowed(member,[b.agent_id],is_admin=False)
        return p

    def _approver(self, p, requester):
        if (type(p) is not Principal or p.tenant_id!=requester.tenant_id or p.user_id==requester.user_id or
            p.external_subject==requester.external_subject or (p.tenant_id,p.user_id) not in self.approvers):
            raise PermissionError('APPROVER_DENIED')
        with self.sessions() as db:
            if 'admin' not in self._roles(db,p): raise PermissionError('APPROVER_DENIED')

    def request(self, intent, *, ttl=MAX_TTL):
        digest=fingerprint(intent)
        if not isinstance(ttl,timedelta) or not timedelta(0)<ttl<=MAX_TTL: raise PermissionError('TTL_DENIED')
        with self._tx() as db:
            p=self._assignment(intent); now=self._now(); rid=uuid4().hex
            db.execute('INSERT INTO approval(id,digest,tenant,requester,requester_subject,state,expires,kind) VALUES (?,?,?,?,?,?,?,?)',
                       (rid,digest,p.tenant_id,p.user_id,p.external_subject,'REQUESTED',(now+ttl).timestamp(),intent.kind))
            return rid

    def approve(self, rid, intent):
        digest=fingerprint(intent)
        with self._tx() as db:
            requester=self._assignment(intent); human=self.human(); self._approver(human,requester); now=self._now()
            row=db.execute('SELECT * FROM approval WHERE id=? AND digest=?',(rid,digest)).fetchone()
            if not row or row['state']!='REQUESTED' or row['expires']<=now.timestamp() or (row['tenant'],row['requester'],row['requester_subject'])!=(requester.tenant_id,requester.user_id,requester.external_subject):
                raise PermissionError('REQUEST_DENIED')
            db.execute('UPDATE approval SET state=\'APPROVED\',approver=?,approver_subject=? WHERE id=?',(human.user_id,human.external_subject,rid))
            return ExecutionApproval(rid,digest,human.user_id,datetime.fromtimestamp(row['expires'],timezone.utc))

    def revoke(self, rid, intent):
        digest=fingerprint(intent)
        with self._tx() as db:
            # Authorized independent approver can revoke even after requester loses access.
            row=db.execute('SELECT * FROM approval WHERE id=? AND digest=?',(rid,digest)).fetchone()
            if not row: raise PermissionError('REQUEST_DENIED')
            requester=Principal(row['requester'],row['tenant'],(),external_subject=row['requester_subject'])
            self._approver(self.human(),requester)
            db.execute('UPDATE approval SET state=\'REVOKED\' WHERE id=?',(rid,))

    def _current(self, db, intent):
        requester=self._assignment(intent); now=self._now(); digest=fingerprint(intent)
        row=db.execute('SELECT * FROM approval WHERE digest=? AND state=\'APPROVED\'',(digest,)).fetchone()
        if not row or row['expires']<=now.timestamp() or (row['tenant'],row['requester'],row['requester_subject'])!=(requester.tenant_id,requester.user_id,requester.external_subject): return None
        self._approver(Principal(row['approver'],row['tenant'],(),external_subject=row['approver_subject']),requester)
        return row,now

    def execution_approval(self, intent):
        try:
            if intent.kind!='execution': return None
            with self._tx() as db:
                value=self._current(db,intent)
                if value is None:return None
                row,_=value
                return ExecutionApproval(row['id'],row['digest'],row['approver'],datetime.fromtimestamp(row['expires'],timezone.utc))
        except Exception:return None

    def marketplace_port(self, intent):
        """Bind exact server-owned intent when composing DG08 ServerPorts.grant."""
        def read(binding):
            try:
                if intent.kind!='marketplace' or binding!=intent.binding:return None
                with self._tx() as db:
                    value=self._current(db,intent)
                    if value is None:return None
                    row,now=value
                    return GrantSnapshot(binding,row['id'],True,False,datetime.fromtimestamp(row['expires'],timezone.utc),now)
            except Exception:return None
        return read

"""MissionTask.v1, internal SQLite lab. Trusted adapters only; no tool dispatcher."""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from .contracts import CanonicalTurnContext
from .mission_schema_lab import DDL
from .mission_lab import Mission, Task


@dataclass(frozen=True)
class Assignment:
    agent_id: str
    capability: str


class ServerAuthority(Protocol):
    def turn(self, request: object, journey_id: str) -> CanonicalTurnContext: ...
    def team(self, mission: Mission) -> tuple[Assignment, ...]: ...


@dataclass(frozen=True)
class WorkItem:
    mission: Mission
    task: Task
    state: str
    payload_sha256: str


@dataclass(frozen=True)
class MissionAccess:
    """Current server-owned turn and still-active Jarvis consent, resolved by mission ID."""
    turn: CanonicalTurnContext
    content_digest: str
    consent_evidence_id: str


@dataclass(frozen=True)
class VerifiedDispatchApproval:
    """Projection of a live DG06 lookup; never deserialize from a request."""
    approval_id: str
    payload_sha256: str
    approver_id: str
    expires_at: datetime
    execution_allowed: bool


class DispatchAuthority(Protocol):
    def current_access(self, request: object, mission_id: str) -> MissionAccess | None: ...
    def verified_approval(self, item: WorkItem) -> VerifiedDispatchApproval | None: ...


@dataclass(frozen=True)
class MissionTaskV1:
    """DG07 handoff. Replay uses the same task ID. Receipt reference is not a bearer grant."""
    item: WorkItem
    approval_id: str
    schema: str = 'MissionTask.v1'
    state: str = 'dispatch_ready'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


class MissionStore:
    """Construct with server-owned gateway, live turn authority and fixed plan resolver."""

    def __init__(self, path, *, gateway, authority: ServerAuthority,
                 dispatch_authority: DispatchAuthority | None = None):
        self.path = path
        self.gateway = gateway
        self.authority = authority
        self.dispatch_authority = dispatch_authority
        with self._transaction() as db:
            for statement in DDL:
                db.execute(statement)

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _resolve(self, request, journey_id):
        candidate = self.gateway.confirmed_candidate(request=request, journey_id=journey_id)
        turn = self.authority.turn(request, journey_id)
        if candidate is None or not isinstance(turn, CanonicalTurnContext):
            raise PermissionError("mission unavailable")
        m = candidate.mission
        expected = Mission(m.mission_id, turn.tenant_id, turn.user_id, turn.thread_id,
                           turn.turn_owner_agent_id, turn.execution_id, turn.request_id)
        if (m != expected or not all(isinstance(v, str) and v.strip() for v in asdict(m).values())
                or turn.ownership_locked is not True or turn.internal_persistence_allowed is not True):
            raise PermissionError("mission unavailable")
        proposal = canonical([candidate.intent.content_digest, candidate.consent_evidence_id])
        scope = asdict(m)
        del scope['mission_id']
        return m, canonical(scope), proposal

    def admit(self, request, journey_id):
        """Atomically persist a confirmed proposal and the server's team assignments."""
        with self._transaction() as db:
            m, scope, proposal = self._resolve(request, journey_id)
            team = tuple(self.authority.team(m))
            if not 2 <= len(team) <= 8 or any(
                not isinstance(a, Assignment) or not all(isinstance(v, str) and v.strip()
                for v in (a.agent_id, a.capability)) for a in team
            ) or len({a.agent_id for a in team}) != len(team):
                raise ValueError("invalid specialist plan")
            plan = canonical([asdict(a) for a in team])
            row = db.execute("SELECT * FROM mission WHERE id=? OR scope=?", (m.mission_id, scope)).fetchone()
            if row:
                if (row['id'], row['scope'], row['proposal'], row['plan']) != (m.mission_id, scope, proposal, plan):
                    raise ValueError("idempotency conflict")
                if row['cancelled']:
                    raise PermissionError("mission cancelled")
            else:
                db.execute("INSERT INTO mission(id,scope,proposal,plan) VALUES(?,?,?,?)",
                           (m.mission_id, scope, proposal, plan))
                for seq, a in enumerate(team):
                    task_id = str(uuid5(NAMESPACE_URL, canonical([scope, m.mission_id, a.agent_id])))
                    db.execute("INSERT INTO task VALUES(?,?,?,?,?)",
                               (task_id, m.mission_id, a.agent_id, a.capability, seq))
            return self._items(db, m, proposal)

    @staticmethod
    def _items(db, m, proposal):
        rows = db.execute("SELECT * FROM task WHERE mission_id=? ORDER BY seq", (m.mission_id,))
        items = []
        for row in rows:
            task = Task(row['id'], row['agent'], row['capability'])
            payload = canonical(['MissionTask.v1', asdict(m), asdict(task), proposal])
            items.append(WorkItem(m, task, 'awaiting_approval', hashlib.sha256(payload.encode()).hexdigest()))
        return tuple(items)

    def _existing(self, db, request, journey_id):
        m, scope, proposal = self._resolve(request, journey_id)
        row = db.execute("SELECT cancelled FROM mission WHERE id=? AND scope=? AND proposal=?",
                         (m.mission_id, scope, proposal)).fetchone()
        if row is None:
            raise PermissionError("mission unavailable")
        return m, proposal, bool(row['cancelled'])

    def _recover(self, db, request, mission_id):
        # Request contributes no identity, consent, capability or approver fields.
        if self.dispatch_authority is None:
            raise PermissionError("mission unavailable")
        access = self.dispatch_authority.current_access(request, mission_id)
        if type(access) is not MissionAccess or not isinstance(access.turn, CanonicalTurnContext):
            raise PermissionError("mission unavailable")
        turn = access.turn
        if turn.ownership_locked is not True or turn.internal_persistence_allowed is not True:
            raise PermissionError("mission unavailable")
        scope = dict(tenant_id=turn.tenant_id, user_id=turn.user_id, thread_id=turn.thread_id,
                     owner_agent_id=turn.turn_owner_agent_id, execution_id=turn.execution_id,
                     correlation_id=turn.request_id)
        proposal = canonical([access.content_digest, access.consent_evidence_id])
        row = db.execute("SELECT cancelled FROM mission WHERE id=? AND scope=? AND proposal=?",
                         (mission_id, canonical(scope), proposal)).fetchone()
        if row is None or row['cancelled']:
            raise PermissionError("mission unavailable")
        return turn, self._items(db, Mission(mission_id=mission_id, **scope), proposal)

    def recover(self, request, mission_id):
        """Recover durable assignments without the original in-memory journey."""
        with self._transaction() as db:
            _, items = self._recover(db, request, mission_id)
            return items

    def dispatch_history(self, request, mission_id):
        """Authorized historical state. Never issues a dispatch decision."""
        with self._transaction() as db:
            self._recover(db, request, mission_id)
            rows = db.execute(
                "SELECT t.id, r.approval_id FROM task t LEFT JOIN dispatch_receipt r "
                "ON r.task_id=t.id WHERE t.mission_id=? ORDER BY t.seq", (mission_id,))
            return tuple(tuple(row) for row in rows)

    def prepare_dispatch(self, request, mission_id, task_id, *, expected_payload_sha256=None):
        """Persist one dispatch decision per assignment, revalidating on every read.

        DG07 must verify current authorization again at claim. No queue/network I/O
        occurs inside the DG02 transaction. A cancelled/revoked decision is never
        returned solely because a historical receipt exists.
        """
        with self._transaction() as db:
            turn, items = self._recover(db, request, mission_id)
            item = next((i for i in items if i.task.task_id == task_id), None)
            if item is None or turn.execution_allowed is not True:
                raise PermissionError("dispatch denied")
            if expected_payload_sha256 is not None and expected_payload_sha256 != item.payload_sha256:
                raise PermissionError("dispatch payload changed")
            grant = self.dispatch_authority.verified_approval(item)
            if (type(grant) is not VerifiedDispatchApproval or grant.execution_allowed is not True
                    or grant.payload_sha256 != item.payload_sha256
                    or not all(isinstance(v, str) and v.strip() for v in (grant.approval_id, grant.approver_id))
                    or grant.approver_id == turn.user_id or not isinstance(grant.expires_at, datetime)
                    or grant.expires_at.utcoffset() is None or grant.expires_at <= datetime.now(timezone.utc)):
                raise PermissionError("dispatch denied")
            receipt = (task_id, grant.approval_id, grant.approver_id, item.payload_sha256)
            previous = db.execute("SELECT task_id, approval_id, approver_id, payload_sha256 "
                                  "FROM dispatch_receipt WHERE task_id=? OR approval_id=?",
                                  (task_id, grant.approval_id)).fetchone()
            if previous is None:
                db.execute("INSERT INTO dispatch_receipt VALUES(?,?,?,?)", receipt)
            elif tuple(previous) != receipt:
                raise PermissionError("dispatch receipt conflict")
            return MissionTaskV1(replace(item, state="dispatch_ready"), grant.approval_id)

    def pending(self, request, journey_id):
        with self._transaction() as db:
            m, proposal, cancelled = self._existing(db, request, journey_id)
            return () if cancelled else self._items(db, m, proposal)

    def cancel(self, request, journey_id):
        with self._transaction() as db:
            m, _, _ = self._existing(db, request, journey_id)
            db.execute("UPDATE mission SET cancelled=1 WHERE id=?", (m.mission_id,))


def _require_catalog_scope(item, intent):
    b, m, t = intent.binding, item.mission, item.task
    if (intent.kind != 'execution' or item.payload_sha256 != intent.payload_sha256
            or (b.tenant_id, b.user_id, b.thread_id, b.execution_id, b.correlation_id,
                b.mission_id, b.task_id, b.agent_id) !=
               (m.tenant_id, m.user_id, m.thread_id, m.execution_id, m.correlation_id,
                m.mission_id, t.task_id, t.agent_id)
            or t.capability != 'catalog.read'):
        raise PermissionError("approval scope mismatch")


def review_approval(item, *, intent, ledger):
    """Read DG06 evidence only. A review never grants execution or a worker lease."""
    from datetime import datetime, timezone

    _require_catalog_scope(item, intent)
    m = item.mission
    from ..services.dg06_approval_lab import ExecutionApproval, fingerprint
    digest = fingerprint(intent)
    receipt = ledger.execution_approval(intent)
    if (type(receipt) is not ExecutionApproval or receipt.intent_sha256 != digest
            or receipt.expires_at <= datetime.now(timezone.utc) or receipt.approver_id == m.user_id):
        raise PermissionError("approval unavailable")
    return receipt.approval_id

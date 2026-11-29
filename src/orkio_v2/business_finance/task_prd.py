"""DG05 R07 V2: small synthetic task-app PRD, proposal only.
The adapter must obtain case ownership, turn, work item and receipt from trusted
server storage; these Python objects are NOT IAM credentials or execution grants.
No public route, persistence, external IO, payments or software execution.
"""
from dataclasses import dataclass, asdict
from enum import Enum
import json
import re
from hashlib import sha256

from .advanced import required_fields, digest
from .business_case import BusinessCase, ProductSpec, TaskTransitionAcceptance, export_case
from .delivery import Requirement
from ..runtime.contracts import CanonicalTurnContext
from ..runtime.mission_lab import Mission, Task
from ..runtime.mission_store_lab import WorkItem

SCHEMA = 'efata.task-app.prd.v1-proposed'
MAX_BYTES = 12_000


class Feature(str, Enum):
    USERS = 'users'
    PROJECTS = 'projects'
    TASK_CRUD = 'task_crud'
    ASSIGNEE = 'assignee'
    PRIORITY = 'priority'
    DUE_DATE = 'due_date'
    DASHBOARD = 'dashboard'
    STATUS = 'status'


# Fixed catalog: no arbitrary instructions, URLs, financial rows or evidence text
# travel to the factory. UI/API implementation remains DG03 ownership.
CATALOG = (
    (Feature.USERS, 'TASK-01', 'Manager lists synthetic team users', 'Only same-tenant synthetic users are listed'),
    (Feature.PROJECTS, 'TASK-02', 'Manager creates and lists projects', 'Project belongs to the active tenant'),
    (Feature.TASK_CRUD, 'TASK-03', 'Member creates, edits, lists and deletes tasks', 'CRUD persists in disposable storage and denies other tenants'),
    (Feature.ASSIGNEE, 'TASK-04', 'Member assigns a responsible user', 'Assignee and task belong to the same tenant'),
    (Feature.PRIORITY, 'TASK-05', 'Member sets task priority', 'Only low, normal or high are accepted'),
    (Feature.DUE_DATE, 'TASK-06', 'Member sets an optional due date', 'Due date is null or a valid ISO calendar date'),
    (Feature.DASHBOARD, 'TASK-07', 'Manager views task counts by status', 'Counts reflect persisted tasks of active tenant only'),
    (Feature.STATUS, 'TASK-08', 'Member advances task status', 'todo to doing; doing to done; done remains done'),
)
TRANSITIONS = (('todo', 'doing'), ('doing', 'done'), ('done', 'done'))


def task_spec() -> ProductSpec:
    return ProductSpec('Synthetic PATROAI task management application', ('member', 'manager'),
        tuple(Requirement(rid, story, (criterion,)) for _, rid, story, criterion in CATALOG),
        ('Tenant isolation required', 'Disposable synthetic storage only', 'Local tests required'),
        ('Payments', 'External network', 'Production data', 'Real account provisioning'),
        TaskTransitionAcceptance('TASK-08', TRANSITIONS))


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)


def _pin(value) -> str:
    return sha256(value.encode('utf-8')).hexdigest()


def _valid_pin(value) -> bool:
    return type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value) is not None


@dataclass(frozen=True)
class OwnedSyntheticCase:
    """Ownership must be loaded by the trusted server adapter, not from PRD JSON."""
    tenant_id: str
    user_id: str
    case: BusinessCase


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    user_id: str
    thread_id: str
    mission_id: str
    task_id: str
    agent_id: str
    owner_agent_id: str
    execution_id: str
    correlation_id: str
    capability: str
    work_sha256: str


@dataclass(frozen=True)
class PrdReceipt:
    scope: Scope
    case_sha256: str
    prd_sha256: str


@dataclass(frozen=True)
class MinimalTaskPRD:
    scope: Scope
    features: tuple[Feature, ...]
    spec: ProductSpec
    case_sha256: str
    premise_trace: tuple[tuple[str, str, str], ...]
    schema: str = SCHEMA
    execution_allowed: bool = False


def _scope(turn: CanonicalTurnContext, item: WorkItem) -> Scope:
    if (type(turn) is not CanonicalTurnContext or type(item) is not WorkItem or
            type(item.mission) is not Mission or type(item.task) is not Task or
            turn.ownership_locked is not True or turn.internal_persistence_allowed is not True or
            item.state != 'awaiting_approval' or not _valid_pin(item.payload_sha256)):
        raise PermissionError('unavailable mission scope')
    m, t = item.mission, item.task
    if m != Mission(m.mission_id, turn.tenant_id, turn.user_id, turn.thread_id,
                    turn.turn_owner_agent_id, turn.execution_id, turn.request_id):
        raise PermissionError('unavailable mission scope')
    result = Scope(m.tenant_id, m.user_id, m.thread_id, m.mission_id, t.task_id, t.agent_id,
                   m.owner_agent_id, m.execution_id, m.correlation_id, t.capability, item.payload_sha256)
    if any(type(v) is not str or not v.strip() or len(v)>200 for v in asdict(result).values()):
        raise PermissionError('unavailable mission scope')
    return result


def _trace(case: BusinessCase):
    if (type(case) is not BusinessCase or case.observation_class != 'SYNTHETIC_FIXTURE'
            or case.observations or case.spec != task_spec()):
        raise ValueError('synthetic minimal task case required')
    artifacts = export_case(case)  # existing independent ledger/provenance validation
    trace = []
    for scenario in case.plan.scenarios:
        a = scenario.assumptions
        if (set(k for k, _ in a.bindings) != required_fields()
                or any(e.kind != 'ASSUMPTION' for e in a.evidence)
                or scenario.projection.evidence_status != 'REFERENCES_DECLARED_NOT_VERIFIED'):
            raise ValueError('complete synthetic assumption bindings required')
        # Digests link assumptions and evidence records without transmitting source text.
        trace.append((scenario.projection.scenario, scenario.projection.assumptions_sha256,
                      digest((a.evidence, a.bindings, scenario.valuation, scenario.valuation_evidence_id))))
    return artifacts.business_case_sha256, tuple(trace)


def _document(scope, case_pin, trace):
    return {'schema': SCHEMA, 'scope': asdict(scope), 'business_case_sha256': case_pin,
            'premise_trace': [list(t) for t in trace], 'evidence_status': 'SYNTHETIC_DECLARED_NOT_VERIFIED',
            'features': [f.value for f, *_ in CATALOG],
            'requirements': [{'id': rid, 'story': story, 'acceptance': criterion} for _, rid, story, criterion in CATALOG],
            'status_transitions': [list(t) for t in TRANSITIONS], 'priority_values': ['low','normal','high'],
            'due_date_format': 'ISO_DATE_OR_NULL', 'environment': 'LAB_ONLY', 'execution_allowed': False,
            'financial_execution_authorized': False, 'review': 'HUMAN_REVIEW_REQUIRED'}


def produce(owned: OwnedSyntheticCase, *, turn: CanonicalTurnContext, item: WorkItem) -> tuple[str, PrdReceipt]:
    """Produce a draft for an admitted work item, never dispatch or authorize it."""
    scope = _scope(turn, item)
    if type(owned) is not OwnedSyntheticCase or (owned.tenant_id, owned.user_id) != (scope.tenant_id, scope.user_id):
        raise PermissionError('unavailable case scope')
    case_pin, trace = _trace(owned.case)
    payload = _canonical(_document(scope, case_pin, trace))
    if len(payload.encode()) > MAX_BYTES:
        raise ValueError('PRD size limit')
    return payload, PrdReceipt(scope, case_pin, _pin(payload))


def inspect(payload: str, *, receipt: PrdReceipt, turn: CanonicalTurnContext, item: WorkItem) -> MinimalTaskPRD:
    """Consumer port: receipt independently loaded from trusted server storage.
    This only validates a proposal. It must not replace approval or ACL checks.
    """
    scope = _scope(turn, item)
    if type(receipt) is not PrdReceipt or receipt.scope != scope:
        raise PermissionError('unavailable PRD scope')
    if (not _valid_pin(receipt.case_sha256) or not _valid_pin(receipt.prd_sha256) or
            type(payload) is not str or len(payload)>MAX_BYTES or len(payload.encode())>MAX_BYTES or
            _pin(payload) != receipt.prd_sha256):
        raise ValueError('PRD integrity mismatch')
    try:
        doc = json.loads(payload)
        if type(doc) is not dict or _canonical(doc) != payload:
            raise ValueError('noncanonical PRD')
        t = doc['premise_trace']
        if (type(t) is not list or len(t)!=3 or any(type(r) is not list or len(r)!=3 for r in t)
                or [r[0] for r in t] != ['pessimistic','base','optimistic']
                or any(not _valid_pin(v) for r in t for v in r[1:])):
            raise ValueError('invalid premise trace')
        trace = tuple(tuple(r) for r in t)
        # Exact canonical equality distinguishes bool from int and rejects unknown fields.
        if payload != _canonical(_document(scope, receipt.case_sha256, trace)):
            raise ValueError('PRD scope, catalog or approval mismatch')
        return MinimalTaskPRD(scope, tuple(f for f,*_ in CATALOG), task_spec(), receipt.case_sha256, trace)
    except (TypeError, KeyError, RecursionError, UnicodeError) as exc:
        raise ValueError('invalid PRD') from exc

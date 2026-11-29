"""DG05 R08: deterministic task app contract, LAB_ONLY, never an execution grant.
Inputs must be freshly resolved by server-owned adapters, never deserialized from
untrusted JSON. Reuses the R07 proposal and existing financial validation.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from typing import Literal

from .task_prd import OwnedSyntheticCase, Scope, produce, inspect
from ..runtime.contracts import CanonicalTurnContext
from ..runtime.mission_store_lab import WorkItem, canonical
from ..services.jarvis_mission_bridge_lab import MissionCandidate

SCHEMA = 'TaskAppPRD.v1'
MAX_BYTES = 16000
# Existing DG03 SQL capability plus proposed full-app capability; never a grant.
FACTORY_CAPABILITIES = frozenset(('dg03.sql.transition.v1', 'dg03.task_app.v1'))
REQUESTS = frozenset((
    'Gerar aplicação de tarefas',
    'EFATÀ, desenvolva uma aplicação de gestão de tarefas para minha empresa.',
    'EFATÀ, crie um aplicativo de gestão de tarefas para a PATROAI, com usuários, projetos, responsáveis, prioridades, prazos e painel de acompanhamento.',
))
# DG03 owns technology selection and implementation. This is a bounded product contract.
ENTITIES = (
    ('user', ('id', 'tenant_id', 'display_name')),
    ('project', ('id', 'tenant_id', 'name')),
    ('task', ('id', 'tenant_id', 'project_id', 'title', 'description', 'assignee_id', 'priority', 'due_date', 'status')),
)
OPERATIONS = ('users.list', 'projects.create', 'projects.list', 'tasks.create',
              'tasks.read', 'tasks.list', 'tasks.update', 'tasks.delete', 'tasks.advance', 'dashboard.count_by_status')
LIMITATIONS = ('synthetic users and data only', 'local disposable storage', 'no external network or providers',
               'no payments or real accounts', 'no production deployment', 'human execution approval independent of PRD')


def _wire(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _sha(value: str):
    return sha256(value.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class TaskAppReceipt:
    scope: Scope
    request_sha256: str
    case_sha256: str
    premise_sha256: str
    prd_sha256: str


@dataclass(frozen=True)
class TaskAppPRD:
    scope: Scope
    request_sha256: str
    case_sha256: str
    premise_sha256: str
    premise_trace: tuple[tuple[str, str, str], ...]
    entities: tuple[tuple[str, tuple[str, ...]], ...] = ENTITIES
    operations: tuple[str, ...] = OPERATIONS
    transitions: tuple[tuple[str, str], ...] = (('todo','doing'), ('doing','done'), ('done','done'))
    priorities: tuple[str, ...] = ('low', 'normal', 'high')
    limitations: tuple[str, ...] = LIMITATIONS
    schema: Literal['TaskAppPRD.v1'] = SCHEMA
    execution_allowed: Literal[False] = False


def _validate_request(candidate, turn, item):
    if (type(candidate) is not MissionCandidate or type(item) is not WorkItem or
            type(turn) is not CanonicalTurnContext or candidate.mission != item.mission or
            turn.governance_mode != 'lab' or
            (candidate.intent.binding.tenant_id, candidate.intent.binding.user_id, candidate.intent.binding.thread_id)
            != (turn.tenant_id, turn.user_id, turn.thread_id)):
        raise PermissionError('request scope denied')
    if item.task.capability not in FACTORY_CAPABILITIES:
        raise PermissionError('not a task-app factory assignment')
    i = candidate.intent
    if i.source not in ('voice', 'text') or type(i.transcript) is not str or i.transcript not in REQUESTS:
        raise ValueError('unsupported bounded task-app request')
    # Match DG04 content digest, then DG02 WorkItem digest (includes proposal consent).
    request_sha = _sha(json.dumps([i.source, i.transcript], ensure_ascii=False, separators=(',', ':')))
    if request_sha != i.content_digest:
        raise ValueError('request digest mismatch')
    proposal = canonical([request_sha, candidate.consent_evidence_id])
    expected = _sha(canonical(['MissionTask.v1', asdict(item.mission), asdict(item.task), proposal]))
    if item.payload_sha256 != expected:
        raise PermissionError('work item/request mismatch')
    return request_sha


def build(owned: OwnedSyntheticCase, *, candidate: MissionCandidate, turn: CanonicalTurnContext,
          item: WorkItem) -> tuple[str, TaskAppReceipt]:
    """No IO or execution; construct only after reading a live confirmed proposal and pending item."""
    request_sha = _validate_request(candidate, turn, item)
    old, old_receipt = produce(owned, turn=turn, item=item)
    base = inspect(old, receipt=old_receipt, turn=turn, item=item)
    premise_sha = _sha(_wire(base.premise_trace))
    prd = TaskAppPRD(base.scope, request_sha, base.case_sha256, premise_sha, base.premise_trace)
    document = asdict(prd)
    document.update({'environment':'LAB_ONLY', 'data_class':'SYNTHETIC_FIXTURE',
                     'review':'HUMAN_REVIEW_REQUIRED', 'financial_execution_authorized':False,
                     'requirements':json.loads(old)['requirements'],
                     'constraints':{'tenant_isolation':True, 'due_date':'ISO_DATE_OR_NULL',
                         'dashboard':'counts by persisted status for active tenant', 'storage':'disposable',
                         'project_and_assignee':'same tenant', 'ui':'local CRUD and dashboard'}})
    wire = _wire(document)
    if len(wire.encode()) > MAX_BYTES:
        raise ValueError('PRD too large')
    return wire, TaskAppReceipt(base.scope, request_sha, base.case_sha256, premise_sha, _sha(wire))


def read_for_factory(payload: str, *, receipt: TaskAppReceipt, owned: OwnedSyntheticCase,
                     candidate: MissionCandidate, turn: CanonicalTurnContext, item: WorkItem) -> TaskAppPRD:
    """Validate exact canonical producer output with fresh trusted inputs and receipt.
    Adapter must retrieve those inputs independently and recheck live ACL/approval
    before execution; this function can only return a proposal specification.
    """
    if type(payload) is not str or len(payload)>MAX_BYTES or len(payload.encode())>MAX_BYTES:
        raise ValueError('invalid PRD size/type')
    if type(receipt) is not TaskAppReceipt:
        raise PermissionError('missing trusted PRD receipt')
    expected, expected_receipt = build(owned, candidate=candidate, turn=turn, item=item)
    if receipt.scope != expected_receipt.scope:
        raise PermissionError('PRD scope mismatch')
    if receipt != expected_receipt or payload != expected:
        raise ValueError('PRD evidence or content mismatch')
    doc = json.loads(expected)
    return TaskAppPRD(receipt.scope, receipt.request_sha256, receipt.case_sha256,
                      receipt.premise_sha256, tuple(tuple(x) for x in doc['premise_trace']))

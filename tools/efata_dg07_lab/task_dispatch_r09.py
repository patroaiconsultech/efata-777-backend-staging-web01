"""DG07 R09: persisted dispatch boundary and historical inert receipt consumer.

R08 cannot authorize dg03.task_app.v1. No callable executor, generic grant,
provider, or new persistence schema is installed here. The first mismatch is
exposed before any mutation of the queue or factory invocation. Only the
existing R07 inert worker can produce the historical receipt read here.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from sqlalchemy import select
from orkio_v2.runtime.mission_store_lab import MissionStore, WorkItem, MissionTaskV1
from orkio_v2.services.dg06_approval_lab import Intent, ExecutionApproval, fingerprint
from orkio_v2.services.dg06_verified_approval_r06 import NativeApprovalLedger
from pg_queue import mission, task, receipt, outbox, task_scope, scope
from worker_r04 import SyntheticStore

TASK_APP = 'dg03.task_app.v1'


class DispatchBlocked(PermissionError):
    """Internal diagnostic only; public adapters must return uniform denial."""


def _item(missions, request, mission_id, task_id):
    if type(missions) is not MissionStore:
        raise DispatchBlocked('MISSION_STORE_REQUIRED')
    try:
        matches = [i for i in missions.recover(request, mission_id)
                   if type(i) is WorkItem and i.task.task_id == task_id]
        if len(matches) != 1:
            raise ValueError
        return matches[0]
    except Exception:
        raise DispatchBlocked('MISSION_ACCESS_DENIED') from None


def prepare_task_app(*, missions, approvals, request, mission_id, task_id, intent):
    """Use the persisted task and native producer, never a projected UI grant.

    R08 intentionally stops at DG06_SCOPE_DENIED for the target capability.
    No queue handle or executor is accepted, so this boundary cannot dispatch
    work on its own. A future producer must be integrated by DG00 explicitly.
    """
    i = _item(missions, request, mission_id, task_id)
    m, t = i.mission, i.task
    if t.capability != TASK_APP:
        raise DispatchBlocked('TASK_APP_CAPABILITY_REQUIRED')
    if type(approvals) is not NativeApprovalLedger or type(intent) is not Intent:
        raise DispatchBlocked('NATIVE_APPROVAL_REQUIRED')
    b = intent.binding
    try:
        if ((m.tenant_id,m.user_id,m.thread_id,m.execution_id,m.correlation_id,m.mission_id,t.task_id,t.agent_id)
                != (b.tenant_id,b.user_id,b.thread_id,b.execution_id,b.correlation_id,b.mission_id,b.task_id,b.agent_id)
                or intent.kind != 'execution' or intent.payload_sha256 != i.payload_sha256
                or b.candidate.plugin_id != TASK_APP):
            raise ValueError
    except Exception:
        raise DispatchBlocked('INTENT_SCOPE_DENIED') from None
    try:
        digest = fingerprint(intent)
    except PermissionError:
        raise DispatchBlocked('DG06_SCOPE_DENIED') from None
    a = approvals.execution_approval(intent)
    if (type(a) is not ExecutionApproval or a.execution_allowed is not True
            or a.intent_sha256 != digest or a.approver_id == m.user_id
            or a.expires_at <= approvals._now()):
        raise DispatchBlocked('DG06_EXECUTION_NOT_AUTHORIZED')
    # A second independent DG02 lookup must agree; R08 never reaches this line
    # since its native producer cannot emit execution_allowed=True.
    dispatch = missions.prepare_dispatch(request, mission_id, task_id)
    if (type(dispatch) is not MissionTaskV1 or dispatch.schema != 'MissionTask.v1'
            or dispatch.state != 'dispatch_ready' or dispatch.approval_id != a.approval_id
            or (dispatch.item.mission,dispatch.item.task,dispatch.item.payload_sha256)
                != (m,t,i.payload_sha256)):
        raise DispatchBlocked('DISPATCH_RECEIPT_MISMATCH')
    if approvals.execution_approval(intent) != a:
        raise DispatchBlocked('APPROVAL_CHANGED')
    return dispatch


@dataclass(frozen=True)
class HistoricalInertReceipt:
    tenant_id: str
    mission_id: str
    task_id: str
    receipt_ref: str
    fence: int
    approval_ref: str
    evidence_sha256: str
    status: str = 'SYNTHETIC_COMPLETED'
    execution_allowed: bool = False
    schema: str = 'DG07.HistoricalInertReceipt.v1'


def read_inert_receipt(*, missions, queue, request, mission_id, task_id):
    """Reopen persisted DG02 and DG07 records; never infer an app completion.

    A current server-owned mission read is required. Historical approval ID is
    evidence, not a live grant. Separate DBs: this is a lab read, not an atomic
    cross-store revocation guarantee. No writer, billing or side effect.
    """
    i = _item(missions, request, mission_id, task_id)
    m, t = i.mission, i.task
    if t.capability != 'catalog.read' or type(queue) is not SyntheticStore or queue.engine.dialect.name != 'sqlite':
        raise DispatchBlocked('INERT_RECEIPT_ONLY')
    with queue.engine.begin() as db:
        queue._guard(db,m.tenant_id)
        if db.scalar(select(mission.c.state).where(scope(mission,m.tenant_id,m.mission_id))) != 'active':
            raise DispatchBlocked('RECEIPT_MISSION_INACTIVE')
        tr = db.execute(select(task).where(task_scope(m.tenant_id,m.mission_id,t.task_id))).mappings().one_or_none()
        if tr is None or tr['state'] != 'done':
            raise DispatchBlocked('RECEIPT_NOT_COMPLETED')
        rows = db.execute(select(receipt).where(scope(receipt,m.tenant_id,m.mission_id),receipt.c.task==t.task_id)).mappings().all()
        if len(rows) != 1:
            raise DispatchBlocked('RECEIPT_INTEGRITY_DENIED')
        r = rows[0]
        if (r['step'],r['cost'],r['final'],r['yield_after'],r['fence'],tr['checkpoint']) != (1,0,1,0,tr['fence'],1):
            raise DispatchBlocked('RECEIPT_INTEGRITY_DENIED')
        events = db.execute(select(outbox).where(scope(outbox,m.tenant_id,m.mission_id),outbox.c.kind=='WorkCompleted')
                            .order_by(outbox.c.seq).limit(1001)).mappings().all()
        if len(events)>1000:
            raise DispatchBlocked('RECEIPT_READ_LIMIT')
        try:
            matches = [p for row in events if (p:=json.loads(row['payload']))['task']==t.task_id]
            if len(matches)!=1:
                raise ValueError
            p=matches[0]; e=p['lab_authorization']
            if ((p['receipt_id'],p['fence'],p['step'],p['cost']) != (r['receipt_id'],r['fence'],1,0)
                    or p['execution_allowed'] is not False or e['payload_sha256']!=i.payload_sha256
                    or not re.fullmatch(r'[0-9a-f]{32}',e['approval_ref'])
                    or not re.fullmatch(r'[0-9a-f]{64}',e['intent_sha256'])):
                raise ValueError
        except (ValueError,TypeError,KeyError):
            raise DispatchBlocked('RECEIPT_INTEGRITY_DENIED') from None
        result=HistoricalInertReceipt(m.tenant_id,m.mission_id,t.task_id,r['receipt_id'],r['fence'],e['approval_ref'],
            sha256(json.dumps(p,sort_keys=True,separators=(',',':')).encode()).hexdigest())
    if _item(missions,request,mission_id,task_id)!=i:
        raise DispatchBlocked('MISSION_ACCESS_CHANGED')
    return result

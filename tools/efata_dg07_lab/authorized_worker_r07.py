"""R07 V2: trusted laboratory composition of DG02/DG06 and R04 durable queue.

Only an inert one-step, zero-cost synthetic completion is implemented. The R06
approval explicitly denies runtime execution; this adapter never changes that
flag, invokes a provider, generates software, or grants access to a document.
DG02 and DG06 use separate databases; revocation across them and the queue is
not atomic. All consumers, including the supplied request, are server-owned.
"""
from dataclasses import dataclass
from sqlalchemy import select
from pg_queue import Lease
from worker_r04 import SyntheticStore, plan, key
from orkio_v2.runtime.mission_store_lab import MissionStore, WorkItem
from orkio_v2.services.dg06_approval_lab import Intent, ExecutionApproval, fingerprint
from orkio_v2.services.dg06_verified_approval_r06 import NativeApprovalLedger


@dataclass(frozen=True)
class LabCompletion:
    tenant_id: str
    mission_id: str
    task_id: str
    approval_ref: str
    receipt_ref: str
    intent_sha256: str
    fence: int
    execution_allowed: bool = False
    status: str = 'SYNTHETIC_COMPLETED'
    schema: str = 'DG07.LabCompletion.v1'


class AuthorizedWorker:
    def __init__(self, *, missions, approvals, queue, request, journey_id, lab_only=False):
        if (lab_only is not True or type(missions) is not MissionStore or
                type(approvals) is not NativeApprovalLedger or type(queue) is not SyntheticStore or
                queue.engine.dialect.name != 'sqlite'):
            raise PermissionError('TRUSTED_DISPOSABLE_LAB_REQUIRED')
        self._missions, self._approvals, self._queue = missions, approvals, queue
        self._request, self._journey = request, journey_id

    def _verify(self, intent):
        """Re-read persisted mission and native-session-bound ledger, not caller grant."""
        try:
            if type(intent) is not Intent or intent.kind != 'execution':
                raise PermissionError
            digest = fingerprint(intent)
            b = intent.binding
            items = self._missions.pending(self._request, self._journey)
            matches = [i for i in items if type(i) is WorkItem and i.task.task_id == b.task_id]
            if len(matches) != 1: raise PermissionError
            i = matches[0]; m, t = i.mission, i.task
            if (i.state != 'awaiting_approval' or i.payload_sha256 != intent.payload_sha256 or
                (m.tenant_id,m.user_id,m.thread_id,m.execution_id,m.correlation_id,m.mission_id,t.task_id,t.agent_id) !=
                (b.tenant_id,b.user_id,b.thread_id,b.execution_id,b.correlation_id,b.mission_id,b.task_id,b.agent_id) or
                t.capability != 'catalog.read' or b.candidate.plugin_id != 'catalog.read'):
                raise PermissionError
            a = self._approvals.execution_approval(intent)
            if (type(a) is not ExecutionApproval or a.intent_sha256 != digest or
                    a.approver_id == m.user_id or a.expires_at <= self._approvals._now() or
                    a.execution_allowed is not False):
                raise PermissionError
            return a
        except Exception:
            raise PermissionError('CURRENT_APPROVAL_REQUIRED') from None

    def _check_plan(self, intent):
        b=intent.binding
        with self._queue.engine.begin() as db:
            self._queue._guard(db,b.tenant_id)
            l=Lease(b.tenant_id,b.mission_id,b.task_id,'plan-check',0,0)
            p=db.execute(select(plan).where(key(plan,l))).mappings().one_or_none()
            if p is None or (p['steps'],p['unit_cost']) != (1,0):
                raise PermissionError('SYNTHETIC_PLAN_REQUIRED')

    def claim(self, intent, worker, *, ttl=30):
        a=self._verify(intent)  # no queue mutation on missing approval
        self._check_plan(intent)
        b=intent.binding
        l=self._queue.claim(b.tenant_id,b.mission_id,worker,ttl,
                           task_id=b.task_id,expected_fence=intent.fence)
        if l is None: raise PermissionError('DUPLICATE_OR_UNAVAILABLE')
        if self._verify(intent)!=a: raise PermissionError('APPROVAL_CHANGED')
        return l

    def _lease(self, intent, l):
        a=self._verify(intent)
        b=intent.binding
        if (type(l) is not Lease or (l.tenant,l.mission,l.task,l.fence,l.checkpoint) !=
                (b.tenant_id,b.mission_id,b.task_id,intent.fence,0)):
            raise PermissionError('LEASE_SCOPE_DENIED')
        self._check_plan(intent)
        with self._queue.engine.begin() as db:
            self._queue._active(db,l) # replay and expired/foreign lease fail closed
        return a

    def reserve(self, intent, l):
        a=self._lease(intent,l)
        if not self._queue.reserve(l): raise PermissionError('RESERVATION_DENIED')
        if self._verify(intent)!=a: raise PermissionError('APPROVAL_CHANGED')

    def complete(self, intent, l):
        a=self._lease(intent,l)
        # Same synthetic receipt key and fence; no external effect between reserve/settle.
        if self._verify(intent)!=a: raise PermissionError('APPROVAL_CHANGED')
        rid=self._queue.settle(l,0,reject_replay=True,lab_evidence={
            'approval_ref':a.approval_id,'intent_sha256':a.intent_sha256,
            'payload_sha256':intent.payload_sha256})
        return LabCompletion(l.tenant,l.mission,l.task,a.approval_id,rid,a.intent_sha256,l.fence)

    def run_once(self, intent, worker, *, ttl=30):
        l=self.claim(intent,worker,ttl=ttl)
        self.reserve(intent,l)
        return self.complete(intent,l)

"""DG07 isolated worker: only deterministic synthetic checkpoints; no tools,
content retrieval, external effects, network, model calls, or autonomous startup.
The caller is a trusted lab harness, not an authenticated runtime adapter.
"""
from dataclasses import dataclass
from pg_queue import Queue, ident, number

@dataclass(frozen=True)
class LabMission:
    tenant: str
    mission: str
    steps: int
    unit_cost: int
    classification: str = 'synthetic'

class LabWorker:
    def __init__(self, queue: Queue, worker: str, *, authorize=None):
        ident(worker)
        if not queue.enforce_tenant_budget:
            raise ValueError('TENANT_BUDGET_REQUIRED')
        self.q, self.worker, self.authorize = queue, worker, authorize

    def _allowed(self, spec):
        # Default deny, never read blobs. Lab permit is NOT IAM approval.
        return spec.classification == 'synthetic' and self.authorize is not None and self.authorize(spec.tenant, spec.mission) is True

    def tick(self, spec: LabMission, *, ttl=30):
        ident(spec.tenant,spec.mission); number(spec.steps,1,100); number(spec.unit_cost); number(ttl,1,3600)
        if not self._allowed(spec): return 'DENIED'
        lease=self.q.claim(spec.tenant,spec.mission,self.worker,ttl)
        if lease is None: return 'IDLE'
        # authorization recheck after acquiring lease; revoke on policy change.
        if not self._allowed(spec):
            self.q.fail(lease,'PERMANENT'); return 'DENIED'
        self.q.heartbeat(lease,ttl)
        if lease.checkpoint >= spec.steps:
            self.q.fail(lease,'PERMANENT'); return 'INVALID_PLAN'
        # Only effect is the atomic DB checkpoint + receipt + outbox. There is
        # no computation/provider action between check and commit. Preflight
        # is advisory; complete rechecks both budgets under locks.
        step=lease.checkpoint+1
        rid=self.q.complete(lease,step,spec.unit_cost,final=step==spec.steps,yield_after=step<spec.steps)
        if rid is None: return 'APPROVAL_REQUIRED'
        if step==spec.steps: return 'DONE'
        # bounded tick relinquishes lease for next worker, without consuming retry
        # budget on healthy progress (only after persisted checkpoint).
        return 'CHECKPOINT'

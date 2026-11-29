"""Read-only lab handoff. DG07 R08 emits inert completion evidence only."""
from dataclasses import dataclass
import json

from .mission_store_lab import _require_catalog_scope


@dataclass(frozen=True)
class WorkerObservation:
    status: str
    receipt_id: str | None = None
    fence: int | None = None
    execution_allowed: bool = False


def _find_completion(queue, item, *, approval_id, intent_sha256, fence):
    """Scan the bounded, server-owned DG07 outbox, scoped by tenant and mission."""
    m, t = item.mission, item.task
    after = 0
    found = None
    evidence = dict(approval_ref=approval_id, intent_sha256=intent_sha256,
                    payload_sha256=item.payload_sha256)
    for _ in range(32):
        page = queue.outbox_page(m.tenant_id, m.mission_id, after)
        for row in page:
            if (row['tenant'] != m.tenant_id or row['mission'] != m.mission_id
                    or type(row['seq']) is not int or row['seq'] <= after):
                raise PermissionError("worker outbox scope mismatch")
            after = row['seq']
            if row['kind'] != 'WorkCompleted':
                continue
            payload = json.loads(row['payload'])
            if payload.get('task') != t.task_id:
                continue
            if (found is not None or payload.get('lab_authorization') != evidence
                    or type(payload.get('fence')) is not int or payload['fence'] != fence
                    or type(payload.get('step')) is not int or payload['step'] != 1
                    or payload.get('receipt_id') != f'1:{fence}'
                    or payload.get('execution_allowed') is not False):
                raise PermissionError("worker receipt mismatch")
            found = WorkerObservation('synthetic_completed', payload['receipt_id'], fence)
        if len(page) < 100:
            return found or WorkerObservation('no_completion_observed')
    raise RuntimeError("worker read window exceeded")


def observe_inert_worker(missions, request, journey_id, task_id, *, ledger, queue, intent_for):
    """Internal composition only. No approval, queue or intent accepted from clients."""
    from ..services.dg06_verified_approval_r06 import NativeApprovalLedger
    from ..services.dg06_approval_lab import ExecutionApproval, fingerprint

    if type(ledger) is not NativeApprovalLedger:
        raise PermissionError("native ledger required")

    def current():
        item = next((i for i in missions.pending(request, journey_id)
                     if i.task.task_id == task_id), None)
        if item is None or item.task.capability != 'catalog.read':
            raise PermissionError("inert task unavailable")
        intent = intent_for(item)
        _require_catalog_scope(item, intent)
        digest = fingerprint(intent)
        proof = ledger.execution_approval(intent)
        if (type(proof) is not ExecutionApproval or proof.intent_sha256 != digest
                or proof.execution_allowed is not False or proof.approver_id == item.mission.user_id
                or proof.expires_at <= ledger._now()):
            raise PermissionError("current inert approval required")
        return item, proof.approval_id, digest, intent.fence

    scope = current()
    item, approval_id, digest, fence = scope
    result = _find_completion(queue, item, approval_id=approval_id, intent_sha256=digest, fence=fence)
    if current() != scope:
        raise PermissionError("worker authority changed")
    return result

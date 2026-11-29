"""Integration with the existing DG06/DG07 SQLite + native IAM laboratory."""
import pytest
from test_dg07_authorized_worker_r07_v2 import composed, native, authority, verified, lab
from orkio_v2.runtime.worker_receipt_lab import observe_inert_worker


def test_real_worker_receipt_and_cancel(composed):
    x = composed
    p = x.reopen()
    def observe():
        return observe_inert_worker(p.ms, x.a.request, x.jid, x.item.task.task_id,
                                    ledger=p.ledger, queue=p.store, intent_for=lambda item: x.intent)
    with pytest.raises(PermissionError):
        observe()
    x.approve(x.intent)
    assert observe().status == 'no_completion_observed'
    result = p.worker.run_once(x.intent, 'r09-test')
    view = observe()
    assert view.status == 'synthetic_completed'
    assert (view.receipt_id, view.fence) == (result.receipt_ref, result.fence)
    assert not view.execution_allowed and observe() == view
    p.ms.cancel(x.a.request, x.jid)
    with pytest.raises(PermissionError):
        observe()

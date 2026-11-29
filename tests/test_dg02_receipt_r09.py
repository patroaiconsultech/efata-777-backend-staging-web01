import json
import unittest
from types import SimpleNamespace
from efata_dg07_lab.durable_queue import Queue

from orkio_v2.runtime.worker_receipt_lab import _find_completion
import test_dg02_dispatch_r07 as prior


class WorkerProof(unittest.TestCase):
    def setUp(self):
        self.f = prior.DispatchProof('test_restart_then_authorized_replays')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.i = self.f.item
        self.f.auth.grants[self.i.task.task_id] = self.f.valid

    def test_pin_replay_and_revocation(self):
        def emit(pin):
            return self.f.store.prepare_dispatch(self.f.request, self.f.mid, self.i.task.task_id,
                                                 expected_payload_sha256=pin)
        with self.assertRaises(PermissionError):
            emit('0' * 64)
        self.assertEqual(self.f.count(), 0)
        self.assertEqual(emit(self.i.payload_sha256), emit(self.i.payload_sha256))
        self.f.auth.grants.clear()
        with self.assertRaises(PermissionError):
            emit(self.i.payload_sha256)
        self.assertEqual(self.f.count(), 1)

    def test_pinned_envelope_at_dg07_queue_boundary(self):
        envelope = self.f.store.prepare_dispatch(
            self.f.request, self.f.mid, self.i.task.task_id,
            expected_payload_sha256=self.i.payload_sha256)
        queue = Queue(self.f.path.with_name('dg07-queue.sqlite'))
        tenant = envelope.item.mission.tenant_id
        task = envelope.item.task.task_id
        for _ in range(2):
            queue.submit(tenant, task, budget=0)
        self.assertEqual(queue.state(tenant, task)['state'], 'queued')
        with self.assertRaises(KeyError):
            queue.state('other', task)
        # This legacy queue has no scoped completion evidence; no claim is made.

    def test_scoped_readback(self):
        m = self.i.mission
        evidence = dict(approval_ref='approval', intent_sha256='1'*64,
                        payload_sha256=self.i.payload_sha256)
        data = dict(task=self.i.task.task_id, step=1, fence=2, receipt_id='1:2',
                    execution_allowed=False, lab_authorization=evidence)
        row = dict(tenant=m.tenant_id, mission=m.mission_id, seq=1, kind='WorkCompleted',
                   payload=json.dumps(data))
        def read(rows):
            q = SimpleNamespace(outbox_page=lambda tenant, mission, after: rows)
            return _find_completion(q, self.i, approval_id='approval', intent_sha256='1'*64, fence=2)
        self.assertEqual(read([]).status, 'no_completion_observed')
        self.assertEqual(read([row]).receipt_id, '1:2')
        self.assertFalse(read([row]).execution_allowed)
        for changed in (dict(tenant='foreign'),dict(mission='foreign'),
                        dict(payload=json.dumps(dict(data, fence=3))),
                        dict(payload=json.dumps(dict(data, execution_allowed=True))),
                        dict(payload=json.dumps(dict(data, lab_authorization={}))),):
            with self.subTest(changed=changed), self.assertRaises(PermissionError):
                read([dict(row, **changed)])

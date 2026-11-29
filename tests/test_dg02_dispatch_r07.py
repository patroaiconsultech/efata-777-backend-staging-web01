"""MissionTask.v1 lab contract. DG04 gateway is real; DG06 and live IAM are fixtures."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from orkio_v2.runtime.mission_store_lab import MissionAccess, MissionStore, VerifiedDispatchApproval
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from test_dg02_mission_store_r06 import Fixtures


def create_in_child(path):
    server = Fixtures()
    gateway = JarvisGatewayLab(sessions=server, authority=server)
    journey = gateway.start(request=server.request, turn_id='turn')['journey_id']
    gateway.confirm(request=server.request, journey_id=journey)
    candidate = gateway.confirmed_candidate(request=server.request, journey_id=journey)
    tasks = MissionStore(path, gateway=gateway, authority=server).admit(server.request, journey)
    # Simulate the separate IAM/consent service retaining this metadata.
    return [tasks[0].mission.mission_id, candidate.intent.content_digest,
            candidate.consent_evidence_id, [task.task.task_id for task in tasks]]


class AuthorityFixture:
    def __init__(self, server, mission_id, digest, consent):
        self.server = server
        self.mission_id = mission_id
        self.access = MissionAccess(replace(server.context, execution_allowed=True), digest, consent)
        self.grants = {}

    def current_access(self, request, mission_id):
        if request is self.server.request and mission_id == self.mission_id:
            return self.access
        return None

    def verified_approval(self, item):
        return self.grants.get(item.task.task_id)


class DispatchProof(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'missions.sqlite'
        result = subprocess.run([sys.executable, __file__, 'admit', str(self.path)],
                                check=True, capture_output=True, text=True, timeout=15)
        mid, digest, consent, ids = json.loads(result.stdout)
        self.server = Fixtures()
        self.auth = AuthorityFixture(self.server, mid, digest, consent)
        self.request, self.mid = self.server.request, mid
        self.store = MissionStore(self.path, gateway=None, authority=self.server, dispatch_authority=self.auth)
        self.tasks = self.store.recover(self.request, mid)
        self.assertEqual([i.task.task_id for i in self.tasks], ids)
        self.item = self.tasks[0]
        self.valid = VerifiedDispatchApproval('receipt-1', self.item.payload_sha256, 'human-2',
                                               datetime.now(timezone.utc) + timedelta(minutes=2), True)

    def prepare(self):
        return self.store.prepare_dispatch(self.request, self.mid, self.item.task.task_id)

    def count(self):
        with sqlite3.connect(self.path) as db:
            return db.execute('SELECT count(*) FROM dispatch_receipt').fetchone()[0]

    def test_restart_then_authorized_replays(self):
        self.auth.grants[self.item.task.task_id] = self.valid
        with ThreadPoolExecutor(4) as pool:
            receipts = list(pool.map(lambda _: self.prepare(), range(8)))
        self.assertEqual(self.count(), 1)
        self.assertTrue(all(r == receipts[0] for r in receipts))
        self.assertEqual((receipts[0].schema, receipts[0].state, receipts[0].approval_id),
                         ('MissionTask.v1', 'dispatch_ready', 'receipt-1'))
        reopened = MissionStore(self.path, gateway=None, authority=self.server, dispatch_authority=self.auth)
        self.assertEqual(reopened.prepare_dispatch(self.request, self.mid, self.item.task.task_id), receipts[0])

    def test_bad_grants_leave_no_receipt(self):
        for grant in (None, {'execution_allowed': True}, replace(self.valid, execution_allowed=False),
                      replace(self.valid, approver_id=self.item.mission.user_id),
                      replace(self.valid, payload_sha256=self.tasks[1].payload_sha256),
                      replace(self.valid, expires_at=datetime(2020,1,1,tzinfo=timezone.utc))):
            self.auth.grants[self.item.task.task_id] = grant
            with self.subTest(grant=grant), self.assertRaises(PermissionError):
                self.prepare()
        self.assertEqual(self.count(), 0)

    def test_revocation_and_receipt_rebinding(self):
        self.auth.grants[self.item.task.task_id] = self.valid
        self.prepare()
        self.auth.grants.clear()
        with self.assertRaises(PermissionError):
            self.prepare()
        second = self.tasks[1]
        self.auth.grants[second.task.task_id] = replace(self.valid, payload_sha256=second.payload_sha256)
        with self.assertRaises(PermissionError):
            self.store.prepare_dispatch(self.request, self.mid, second.task.task_id)
        self.assertEqual(self.count(), 1)

    def test_live_scope_and_task_required(self):
        self.auth.grants[self.item.task.task_id] = self.valid
        access = self.auth.access
        for field, value in [('tenant_id','foreign'), ('thread_id','other'), ('execution_allowed',False)]:
            self.auth.access = replace(access, turn=replace(access.turn, **{field:value}))
            with self.subTest(field=field), self.assertRaises(PermissionError):
                self.prepare()
        self.auth.access = replace(access, consent_evidence_id='stale')
        with self.assertRaises(PermissionError):
            self.prepare()
        self.auth.access = access
        with self.assertRaises(PermissionError):
            self.store.prepare_dispatch(self.request, self.mid, 'foreign-task')
        with self.assertRaises(PermissionError):
            self.store.recover({'tenant_id':'tenant'}, self.mid)
        self.assertEqual(self.count(), 0)

    def test_absent_runtime_adapter_fails_closed(self):
        default = MissionStore(self.path, gateway=None, authority=self.server)
        with self.assertRaises(PermissionError):
            default.prepare_dispatch(self.request, self.mid, self.item.task.task_id)
        self.assertEqual(self.count(), 0)


if __name__ == '__main__' and sys.argv[1:2] == ['admit']:
    print(json.dumps(create_in_child(sys.argv[2])))

"""DG09 consumer regressions for the pinned DG02 R07 V2 catalog."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import unittest

from mission_recovery_r07 import (MissionRecoveryLab, ParityError, SCHEMA_SHA256,
                                  canonical, digest)
from test_dg02_dispatch_r07 import AuthorityFixture
from test_dg02_mission_store_r06 import Fixtures
from orkio_v2.runtime.mission_store_lab import MissionStore, VerifiedDispatchApproval
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab


class DispatchRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.server = Fixtures()
        self.gateway = JarvisGatewayLab(sessions=self.server, authority=self.server)
        self.jid = self.gateway.start(request=self.server.request, turn_id='turn')['journey_id']
        self.gateway.confirm(request=self.server.request, journey_id=self.jid)
        candidate = self.gateway.confirmed_candidate(request=self.server.request, journey_id=self.jid)
        self.mid = candidate.mission.mission_id
        self.auth = AuthorityFixture(self.server, self.mid, candidate.intent.content_digest,
                                     candidate.consent_evidence_id)
        self.lab = MissionRecoveryLab(gateway=self.gateway, authority=self.server,
                                      dispatch_authority=self.auth)
        self.addCleanup(self.lab.__exit__, None, None, None)
        self.item, *_ = self.lab.blue_store.admit(self.server.request, self.jid)
        self.tid = self.item.task.task_id
        self.valid = VerifiedDispatchApproval('approval-r08', self.item.payload_sha256, 'human-2',
                                             datetime.now(timezone.utc)+timedelta(minutes=5), True)
        self.auth.grants[self.tid] = self.valid
        self.receipt = self.lab.blue_store.prepare_dispatch(self.server.request, self.mid, self.tid)
        self.lab.attach(self.server.request, self.jid, self.tid, b'synthetic artifact')

    def mutate(self, sql, args=()):
        with closing(sqlite3.connect(self.lab.blue)) as db, db:
            db.execute(sql, args)

    def test_populated_receipt_restore_replay_rollback(self):
        before = self.lab.seal()
        self.assertEqual(before['schema_sha256'], SCHEMA_SHA256)
        self.assertEqual(before['tables']['dispatch_receipt']['count'], 1)
        self.assertEqual(before['tenants']['tenant']['dispatch_receipt']['count'], 1)
        green = self.lab.restore()
        self.assertEqual(green.recover(self.server.request, self.mid)[0], self.item)
        self.assertEqual(green.prepare_dispatch(self.server.request, self.mid, self.tid), self.receipt)
        self.assertEqual(self.lab.parity(self.lab.green), before)
        green.cancel(self.server.request, self.jid)
        self.assertEqual(self.lab.rollback(), before)
        self.assertFalse(self.lab.green.exists())
        self.assertFalse(before['execution_allowed'])

    def test_revoked_approval_is_not_restored_as_authority(self):
        before = self.lab.seal(); green = self.lab.restore()
        self.auth.grants.clear()
        with self.assertRaises(PermissionError):
            green.prepare_dispatch(self.server.request, self.mid, self.tid)
        self.assertEqual(before, self.lab.parity(self.lab.green))

    def test_missing_adapter_and_cross_tenant_denied_after_restore(self):
        before = self.lab.seal(); green = self.lab.restore()
        reopened = MissionStore(self.lab.green, gateway=None, authority=self.server)
        with self.assertRaises(PermissionError):
            reopened.prepare_dispatch(self.server.request, self.mid, self.tid)
        self.auth.access = replace(self.auth.access, turn=replace(self.auth.access.turn, tenant_id='foreign'))
        with self.assertRaises(PermissionError):
            green.prepare_dispatch(self.server.request, self.mid, self.tid)
        self.assertEqual(before, self.lab.parity(self.lab.green))

    def test_payload_tampering_denied(self):
        self.mutate('UPDATE dispatch_receipt SET payload_sha256=?', ('0'*64,))
        with self.assertRaisesRegex(ParityError, 'payload mismatch'):
            self.lab.seal()
        self.assertFalse(self.lab.snapshot.exists())

    def test_self_approval_tampering_denied(self):
        self.mutate('UPDATE dispatch_receipt SET approver_id=?', (self.item.mission.user_id,))
        with self.assertRaisesRegex(ParityError, 'identity mismatch'):
            self.lab.seal()

    def test_unknown_table_denied(self):
        self.mutate('CREATE TABLE unexpected(id TEXT)')
        with self.assertRaisesRegex(ParityError, 'unexpected schema'):
            self.lab.seal()

    def test_same_table_names_altered_ddl_denied(self):
        self.mutate('ALTER TABLE dispatch_receipt ADD COLUMN surprise TEXT')
        with self.assertRaisesRegex(ParityError, 'unexpected schema'):
            self.lab.seal()

    def test_unexpected_index_denied(self):
        self.mutate('CREATE INDEX rogue ON dispatch_receipt(approver_id)')
        with self.assertRaisesRegex(ParityError, 'unexpected schema'):
            self.lab.seal()

    def test_missing_receipt_table_denied(self):
        self.mutate('DROP TABLE dispatch_receipt')
        with self.assertRaisesRegex(ParityError, 'unexpected schema'):
            self.lab.seal()

    def test_orphan_receipt_denied(self):
        self.mutate('UPDATE dispatch_receipt SET task_id=?', ('missing',))
        with self.assertRaisesRegex(ParityError, 'database integrity'):
            self.lab.seal()

    def test_null_receipt_task_denied(self):
        # SQLite TEXT PRIMARY KEY can accept NULL unless explicitly NOT NULL.
        self.mutate('UPDATE dispatch_receipt SET task_id=NULL')
        with self.assertRaisesRegex(ParityError, 'dispatch receipt task mismatch'):
            self.lab.seal()

    def test_two_tenant_receipt_grouping(self):
        # A second synthetic tenant is seeded to test grouping, not to grant auth.
        with closing(sqlite3.connect(self.lab.blue)) as db, db:
            scope, proposal, plan = db.execute('SELECT scope,proposal,plan FROM mission WHERE id=?',(self.mid,)).fetchone()
            identity = json.loads(scope); identity['tenant_id']='tenant-b'
            db.execute('INSERT INTO mission VALUES(?,?,?,?,?)',('m-b',canonical(identity).decode(),proposal,plan,0))
            db.execute('INSERT INTO task VALUES(?,?,?,?,?)',('t-b','m-b','agent-b','preview',0))
            payload = digest(canonical(['MissionTask.v1',dict(identity,mission_id='m-b'),
                                        {'task_id':'t-b','agent_id':'agent-b','capability':'preview'},proposal]))
            db.execute('INSERT INTO dispatch_receipt VALUES(?,?,?,?)',('t-b','approval-b','human-b',payload))
        before = self.lab.seal(); self.lab.restore()
        self.assertEqual(before['tables']['dispatch_receipt']['count'],2)
        self.assertEqual(before['tenants']['tenant']['dispatch_receipt']['count'],1)
        self.assertEqual(before['tenants']['tenant-b']['dispatch_receipt']['count'],1)
        self.assertNotEqual(before['tenants']['tenant']['dispatch_receipt']['sha256'],before['tenants']['tenant-b']['dispatch_receipt']['sha256'])
        self.assertEqual(before,self.lab.parity(self.lab.green))

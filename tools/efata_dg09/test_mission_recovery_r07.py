"""R07 consumer proof against the pinned R06 DG02/DG04/DG03 lab code."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing

from mission_recovery_r07 import MissionRecoveryLab, ParityError
from test_dg02_mission_store_r06 import Fixtures
from orkio_v2.runtime.mission_store_lab import MissionStore
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_mission_proposal import ProposalRejected
from efata_dg03_lab import factory


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.a = Fixtures()
        self.g = JarvisGatewayLab(sessions=self.a, authority=self.a)
        self.lab = MissionRecoveryLab(gateway=self.g, authority=self.a)
        self.addCleanup(self.lab.__exit__, None, None, None)
        self.jid = self.g.start(request=self.a.request, turn_id='turn')['journey_id']
        self.g.confirm(request=self.a.request, journey_id=self.jid)
        self.items = self.lab.blue_store.admit(self.a.request, self.jid)
        self.content = factory.generate(factory.ACCEPTANCE)
        self.task = self.items[0].task.task_id
        self.lab.attach(self.a.request, self.jid, self.task, self.content)

    def test_restore_replay_and_rollback(self):
        before = self.lab.seal()
        restored = self.lab.restore()
        self.assertEqual(restored.pending(self.a.request, self.jid), self.items)
        self.assertEqual(restored.admit(self.a.request, self.jid), self.items)
        self.assertEqual(self.lab.parity(self.lab.green), before)
        restored.cancel(self.a.request, self.jid)
        self.assertEqual(restored.pending(self.a.request, self.jid), ())
        self.assertNotEqual(self.lab.parity(self.lab.green), before)
        self.assertEqual(self.lab.rollback(), before)
        self.assertFalse(self.lab.green.exists())
        self.assertEqual(self.lab.blue_store.pending(self.a.request, self.jid), self.items)
        self.assertFalse(before['execution_allowed'])

    def test_artifact_replay_and_conflict(self):
        before = self.lab.parity(self.lab.blue)
        self.lab.attach(self.a.request, self.jid, self.task, self.content)
        with self.assertRaises(ParityError):
            self.lab.attach(self.a.request, self.jid, self.task, b'different')
        self.assertEqual(before, self.lab.parity(self.lab.blue))

    def test_unknown_task_and_spoof_denied(self):
        with self.assertRaises(PermissionError):
            self.lab.attach(self.a.request, self.jid, 'unknown', self.content)
        with self.assertRaises((PermissionError, ProposalRejected)):
            self.lab.attach({'tenant_id':'tenant'}, self.jid, self.task, self.content)

    def test_corrupt_artifact_detected(self):
        with closing(sqlite3.connect(self.lab.blue)) as db, db:
            db.execute('UPDATE lab_artifact SET content=?', (b'corrupt',))
        with self.assertRaisesRegex(ParityError, 'checksum'):
            self.lab.seal()

    def test_snapshot_tamper_denied(self):
        self.lab.seal()
        with self.lab.snapshot.open('ab') as f:
            f.write(b'x')
        with self.assertRaisesRegex(ParityError, 'changed'):
            self.lab.restore()
        self.assertFalse(self.lab.green.exists())

    def test_rollback_refuses_changed_blue(self):
        self.lab.seal(); self.lab.restore()
        self.lab.blue_store.cancel(self.a.request, self.jid)
        with self.assertRaisesRegex(ParityError, 'blue changed'):
            self.lab.rollback()
        self.assertTrue(self.lab.green.exists())

    def test_fresh_gateway_denies_even_with_persisted_mission(self):
        self.lab.seal(); self.lab.restore()
        fresh = JarvisGatewayLab(sessions=self.a, authority=self.a)
        reopened = MissionStore(self.lab.green, gateway=fresh, authority=self.a)
        with self.assertRaisesRegex(ProposalRejected, 'JARVIS_JOURNEY_DENIED'):
            reopened.pending(self.a.request, self.jid)
        self.assertEqual(self.lab.parity(self.lab.green)['tables']['mission']['count'], 1)

    def test_new_process_database_recovery(self):
        before = self.lab.seal(); self.lab.restore()
        script = 'import sqlite3,sys,json; c=sqlite3.connect(sys.argv[1],uri=True); print(json.dumps([c.execute("SELECT count(*) FROM "+t).fetchone()[0] for t in ("mission","task","lab_artifact")]))'
        p = subprocess.run([sys.executable, '-I', '-c', script, self.lab.green.as_uri()+'?mode=ro'], capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(json.loads(p.stdout), [1,2,1])
        self.assertEqual(before, self.lab.parity(self.lab.green))

    def test_revoked_authority_denied_after_restore(self):
        self.lab.seal(); restored = self.lab.restore()
        self.a.active = False
        with self.assertRaises((PermissionError, ProposalRejected)):
            restored.pending(self.a.request, self.jid)

    def test_two_tenant_receipt(self):
        # One real admitted tenant in fixture, plus an isolated second fixture
        # directly seeded as synthetic DB rows to test grouping only (not auth).
        with closing(sqlite3.connect(self.lab.blue)) as db, db:
            scope = json.dumps({'tenant_id':'tenant-b'})
            db.execute('INSERT INTO mission VALUES(?,?,?,?,?)', ('m-b', scope, '[]','[]',0))
            db.execute('INSERT INTO task VALUES(?,?,?,?,?)', ('t-b','m-b','a','preview',0))
        receipt = self.lab.seal(); self.lab.restore()
        self.assertEqual(receipt['tenants']['tenant']['task']['count'],2)
        self.assertEqual(receipt['tenants']['tenant-b']['task']['count'],1)
        self.assertEqual(receipt, self.lab.parity(self.lab.green))


def demo():
    from time import perf_counter
    t = RecoveryTests('test_restore_replay_and_rollback'); t.setUp()
    try:
        start=perf_counter(); before=t.lab.seal(); store=t.lab.restore(); restored=t.lab.parity(t.lab.green)
        replay=store.admit(t.a.request,t.jid); after_replay=t.lab.parity(t.lab.green)
        fresh=JarvisGatewayLab(sessions=t.a,authority=t.a)
        try:
            MissionStore(t.lab.green,gateway=fresh,authority=t.a).pending(t.a.request,t.jid)
        except ProposalRejected as e:
            mismatch=str(e)
        else:
            raise AssertionError('expected fresh gateway mismatch')
        store.cancel(t.a.request,t.jid); rolled=t.lab.rollback()
        assert before==restored==after_replay==rolled and replay==t.items
        print(json.dumps({'before':before,'restored':restored,'after_replay':after_replay,'after_rollback':rolled,'equal':True,'replay_count':len(replay),'first_observable_mismatch':mismatch,'elapsed_seconds_local':perf_counter()-start,'production_writes':0},indent=2))
    finally:
        t.doCleanups()

if __name__=='__main__':
    if sys.argv[1:]==['--demo']:
        demo()
    else:
        unittest.main()

"""R05: public writer exclusivity and manual recovery. SQLite serialized lab only."""
import tempfile, unittest
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from sqlalchemy import create_engine, event, select, func
from pg_queue import Queue, Lease, metadata, mission, task, receipt, tenant_budget, outbox
from worker_r04 import SyntheticStore, extra, control, reservation

class WriterExclusion(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.e=create_engine('sqlite:///'+d.name+'/lab.db',connect_args={'timeout':15}); self.addCleanup(self.e.dispose)
        @event.listens_for(self.e,'connect')
        def init(c,r): c.isolation_level=None; c.execute('PRAGMA foreign_keys=ON')
        @event.listens_for(self.e,'begin')
        def begin(c): c.exec_driver_sql('BEGIN IMMEDIATE')
        metadata.create_all(self.e); extra.create_all(self.e)
        self.now=datetime.now(timezone.utc)
        self.s=SyntheticStore(self.e,sqlite_lab=True,clock=lambda:self.now)
        self.q=Queue(self.e,sqlite_lab=True,clock=lambda:self.now,enforce_tenant_budget=True)
        self.s.seed_tenant('r4',10); self.s.seed_task('r4','m','a',10,2,4)
    def count(self,tab,*where):
        with self.e.connect() as db: return db.scalar(select(func.count()).select_from(tab).where(*where))
    def test_every_legacy_boundary_denies(self):
        l=self.s.claim('r4','m','w'); self.s.reserve(l)
        ops=[lambda:self.q.configure_tenant('r4',10),lambda:self.q.create_mission('r4','x',1),lambda:self.q.submit('r4','m','x'),lambda:self.q.claim('r4','m','w'),lambda:self.q.preflight(l,1),lambda:self.q.heartbeat(l),lambda:self.q.complete(l,1,4,True),lambda:self.q.fail(l,'PERMANENT'),lambda:self.q.revoke('r4','m'),lambda:self.q.events('r4','m'),lambda:self.q.read_receipt('r4','m','a',1)]
        before=self.count(outbox)
        for op in ops:
            with self.subTest(op=op), self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): op()
        self.assertEqual(self.count(outbox),before); self.assertEqual(self.count(receipt),0); self.assertEqual(self.s.quota_snapshot('r4')['held'],4)
        self.s.settle(l,4); self.assertEqual(self.s.quota_snapshot('r4')['spent'],4)
    def test_disable_budget_cannot_bypass(self):
        q=Queue(self.e,sqlite_lab=True)
        with self.assertRaisesRegex(ValueError,'TENANT_BUDGET_REQUIRED'): q.create_mission('r4','x',1)
        self.assertEqual(self.count(mission,mission.c.mission=='x'),0)
    def test_old_instance_after_adoption_denied(self):
        self.q.configure_tenant('fresh',10); self.s.seed_tenant('fresh',10)
        with self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): self.q.create_mission('fresh','m',1)
    def test_legacy_first_blocks_adoption(self):
        self.q.configure_tenant('old',10); self.q.create_mission('old','m',10); self.q.submit('old','m','a')
        l=self.q.claim('old','m','w')
        with self.assertRaisesRegex(ValueError,'EXCLUSIVE_R04_TENANT_REQUIRED'): self.s.seed_tenant('old',10)
        self.assertEqual(self.count(control,control.c.tenant=='old'),0)
        self.q.complete(l,1,3,True)
    def test_race_first_writer_has_exclusive_tenant(self):
        for i in range(5):
            t=f'race{i}'; self.q.configure_tenant(t,10); gate=Barrier(2)
            def old():
                gate.wait()
                try: self.q.create_mission(t,'m',10); return 'R03'
                except ValueError as e: self.assertEqual(str(e),'R04_EXCLUSIVE_TENANT'); return 'DENIED'
            def new():
                gate.wait()
                try: self.s.seed_tenant(t,10); return 'R04'
                except ValueError as e: self.assertEqual(str(e),'EXCLUSIVE_R04_TENANT_REQUIRED'); return 'DENIED'
            with ThreadPoolExecutor(2) as pool:
                a=pool.submit(old); b=pool.submit(new); r={a.result(),b.result()}
            self.assertIn('DENIED',r); self.assertEqual(self.count(control,control.c.tenant==t)+self.count(mission,mission.c.tenant==t),1)
    def test_kill_does_not_unlock_legacy(self):
        self.s.kill('r4')
        with self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): self.q.create_mission('r4','new',1)
        with self.assertRaisesRegex(ValueError,'LAB_DISABLED'): self.s.quota_snapshot('r4')
    def test_reap_releases_stale_reservation_only(self):
        a=self.s.claim('r4','m','a',ttl=1); self.s.reserve(a)
        self.s.seed_task('r4','other','b',10,2,3); b=self.s.claim('r4','other','b',ttl=10); self.s.reserve(b)
        self.assertEqual(self.s.quota_snapshot('r4')['available'],3)
        self.now+=timedelta(seconds=2); self.assertEqual(self.s.reap_expired('r4'),1); self.assertEqual(self.s.reap_expired('r4'),0)
        self.assertEqual(self.s.quota_snapshot('r4')['held'],3)
        with self.assertRaisesRegex(ValueError,'STALE'): self.s.settle(a,4)
        c=self.s.claim('r4','m','c'); self.assertGreater(c.fence,a.fence); self.assertTrue(self.s.reserve(c)); self.s.settle(c,4)
        self.assertEqual(self.s.quota_snapshot('r4')['available'],3)
    def test_reap_bounded_and_exhaustion(self):
        self.s.seed_task('r4','n','b',10,1,1,max_attempts=1)
        l=self.s.claim('r4','n','w',ttl=1); self.s.reserve(l)
        a=self.s.claim('r4','m','w',ttl=1); self.s.reserve(a); self.now+=timedelta(seconds=2)
        self.assertEqual(self.s.reap_expired('r4',limit=1),1); self.assertEqual(self.s.reap_expired('r4',limit=1),1)
        self.assertIsNone(self.s.claim('r4','n','w')); self.assertEqual(self.s.quota_snapshot('r4')['held'],0)
        with self.assertRaises(ValueError): self.s.reap_expired('r4',limit=0)
    def test_reap_rollback_outbox_failure(self):
        l=self.s.claim('r4','m','w',ttl=1); self.s.reserve(l); self.now+=timedelta(seconds=2)
        original=self.s._q._event
        def fault(*a): raise RuntimeError('fault')
        self.s._q._event=fault
        with self.assertRaises(RuntimeError): self.s.reap_expired('r4')
        self.assertEqual(self.s.quota_snapshot('r4')['held'],4)
        self.s._q._event=original; self.assertEqual(self.s.reap_expired('r4'),1)
    def test_quota_read_only_and_scope(self):
        self.s.seed_tenant('other',5); a=self.s.claim('r4','m','w'); self.s.reserve(a)
        n=self.count(outbox); x=self.s.quota_snapshot('r4'); self.assertEqual(x,{'version':'QuotaSnapshot.v1','tenant':'r4','budget':10,'spent':0,'held':4,'available':6,'authority':'LAB_ONLY'})
        self.assertEqual(self.s.quota_snapshot('other')['available'],5); self.assertEqual(self.count(outbox),n)
        with self.assertRaises(ValueError): self.s.quota_snapshot('unknown')

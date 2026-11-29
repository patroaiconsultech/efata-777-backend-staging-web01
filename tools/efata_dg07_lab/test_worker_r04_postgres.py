"""Opt-in qualification ONLY on a dedicated local Unix-socket lab PostgreSQL DB.
No network host, credentials, environment DSN or production migration. An operator
must explicitly set DG07_RUN_LOCAL_PG=1 and prepare efata_dg07_r04_lab beforehand.
Creates/drops only a fresh random schema inside that designated lab database.
"""
import os, time, uuid, unittest
from threading import Barrier
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import create_engine, event, select, func
from sqlalchemy.schema import CreateSchema, DropSchema
from pg_queue import metadata, tenant_budget, receipt
from worker_r04 import SyntheticStore, extra, reservation
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic_r04_proposal import upgrade

@unittest.skipUnless(os.environ.get('DG07_RUN_LOCAL_PG')=='1','explicit local PostgreSQL lab opt-in required')
class PGQualification(unittest.TestCase):
    def setUp(self):
        self.schema='dg07_lab_'+uuid.uuid4().hex
        # Explicit Unix socket and database; never read a configured DSN.
        url='postgresql+psycopg:///efata_dg07_r04_lab?host=/var/run/postgresql'
        self.admin=create_engine(url,connect_args={'connect_timeout':5})
        self.addCleanup(self.admin.dispose)
        with self.admin.begin() as db: db.execute(CreateSchema(self.schema))
        self.addCleanup(self.drop_schema)
        self.e=create_engine(url,connect_args={'connect_timeout':5,'options':f'-c search_path={self.schema} -c lock_timeout=5000 -c statement_timeout=10000'})
        self.addCleanup(self.e.dispose)
        with self.e.begin() as db:
            metadata.create_all(db); upgrade(Operations(MigrationContext.configure(db)))
        self.s=SyntheticStore(self.e); self.s.seed_tenant('t',10); self.s.seed_task('t','m','a',10,2,4)
    def drop_schema(self):
        with self.admin.begin() as db: db.execute(DropSchema(self.schema,cascade=True))
    def count(self,table):
        with self.e.connect() as db: return db.scalar(select(func.count()).select_from(table))
    def test_concurrent_claim(self):
        gate=Barrier(8)
        def f(i): gate.wait(); return self.s.claim('t','m',str(i))
        with ThreadPoolExecutor(8) as e: ls=list(e.map(f,range(8)))
        self.assertEqual(sum(x is not None for x in ls),1)
    def test_concurrent_reservation_and_settle(self):
        self.s.seed_task('t','n','b',10,1,7); a=self.s.claim('t','m','a'); b=self.s.claim('t','n','b'); gate=Barrier(2)
        def f(l): gate.wait(); return self.s.reserve(l)
        with ThreadPoolExecutor(2) as e: ok=list(e.map(f,[a,b]))
        self.assertEqual(sum(ok),1); l=[a,b][ok.index(True)]; amt=[4,7][ok.index(True)]
        rid=self.s.settle(l,amt); self.assertEqual(self.s.settle(l,amt),rid); self.assertEqual(self.count(receipt),1)
        with self.e.connect() as db: self.assertEqual(db.scalar(select(tenant_budget.c.spent)),amt)
    def test_real_clock_fence_and_recovery(self):
        a=self.s.claim('t','m','a',ttl=1); self.s.reserve(a); time.sleep(1.15); b=self.s.claim('t','m','b',ttl=10)
        self.assertGreater(b.fence,a.fence); self.assertTrue(self.s.reserve(b))
        with self.assertRaisesRegex(ValueError,'STALE'): self.s.settle(a,4)
        self.s.settle(b,4); self.assertEqual(self.count(receipt),1)
    def test_cancel_serialization(self):
        l=self.s.claim('t','m','a'); self.s.reserve(l); gate=Barrier(2)
        def f():
            gate.wait()
            try: self.s.settle(l,4); return True
            except ValueError as e: self.assertIn('MISSION_INACTIVE',str(e)); return False
        def c(): gate.wait(); self.s.cancel('t','m')
        with ThreadPoolExecutor(2) as e:
            a=e.submit(f); b=e.submit(c); ok=a.result(); b.result()
        self.assertEqual(self.count(receipt),int(ok))
        with self.e.connect() as db: self.assertEqual(db.scalar(select(func.count()).select_from(reservation).where(reservation.c.state=='held')),0)
    def test_r05_writer_exclusion_and_race(self):
        from pg_queue import Queue, mission
        from worker_r04 import control
        q=Queue(self.e,enforce_tenant_budget=True)
        with self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): q.create_mission('t','legacy',1)
        q.configure_tenant('race',10); gate=Barrier(2)
        def old():
            gate.wait()
            try: q.create_mission('race','m',10); return True
            except ValueError as e: self.assertEqual(str(e),'R04_EXCLUSIVE_TENANT'); return False
        def new():
            gate.wait()
            try: self.s.seed_tenant('race',10); return True
            except ValueError as e: self.assertEqual(str(e),'EXCLUSIVE_R04_TENANT_REQUIRED'); return False
        with ThreadPoolExecutor(2) as pool:
            a=pool.submit(old); b=pool.submit(new); self.assertEqual(int(a.result())+int(b.result()),1)
        with self.e.connect() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(control).where(control.c.tenant=='race'))+db.scalar(select(func.count()).select_from(mission).where(mission.c.tenant=='race')),1)
    def test_r05_kill_serializes_settlement(self):
        l=self.s.claim('t','m','w'); self.s.reserve(l); gate=Barrier(2)
        def settle():
            gate.wait()
            try: self.s.settle(l,4); return True
            except ValueError as e: self.assertIn('LAB_DISABLED',str(e)); return False
        def kill(): gate.wait(); self.s.kill('t')
        with ThreadPoolExecutor(2) as pool:
            a=pool.submit(settle); b=pool.submit(kill); ok=a.result(); b.result()
        self.assertEqual(self.count(receipt),int(ok))
        with self.e.connect() as db: self.assertEqual(db.scalar(select(func.count()).select_from(reservation).where(reservation.c.state=='held')),0)

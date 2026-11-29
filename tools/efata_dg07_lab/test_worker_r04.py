import tempfile, unittest, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path
from threading import Barrier
from sqlalchemy import create_engine, select, func, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable
from alembic.migration import MigrationContext
from alembic.operations import Operations
import io
from pg_queue import metadata, tenant_budget, mission, task, receipt, outbox
from worker_r04 import SyntheticStore, extra, control, plan, reservation
import alembic_r04_proposal as migration

class R04(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.url='sqlite:///'+d.name+'/queue.db'
        self.e=create_engine(self.url,connect_args={'timeout':15}); self.addCleanup(self.e.dispose)
        @event.listens_for(self.e,'connect')
        def init(c,r):
            c.isolation_level=None; c.execute('PRAGMA foreign_keys=ON')
        @event.listens_for(self.e,'begin')
        def begin(c): c.exec_driver_sql('BEGIN IMMEDIATE')
        metadata.create_all(self.e); extra.create_all(self.e)
        self.now=datetime.now(timezone.utc)
        self.s=SyntheticStore(self.e,sqlite_lab=True,clock=lambda:self.now)
        self.s.seed_tenant('t',10); self.s.seed_task('t','m','a',10,2,4)
    def val(self,col,*conds):
        with self.e.connect() as db: return db.scalar(select(col).where(*conds))
    def count(self,tab,*conds):
        with self.e.connect() as db: return db.scalar(select(func.count()).select_from(tab).where(*conds))
    def claim(self): return self.s.claim('t','m','w',ttl=10)
    def test_reserve_before_spend(self):
        l=self.claim(); self.assertTrue(self.s.reserve(l)); self.assertTrue(self.s.reserve(l)); self.assertEqual(self.count(reservation),1); self.assertEqual(self.val(tenant_budget.c.spent),0)
        self.assertEqual(self.s.settle(l,3),'1:1'); self.assertEqual(self.val(tenant_budget.c.spent),3); self.assertEqual(self.val(reservation.c.actual),3)
    def test_no_reservation_no_commit(self):
        l=self.claim()
        with self.assertRaisesRegex(ValueError,'RESERVATION_REQUIRED'): self.s.settle(l,1)
        self.assertEqual(self.count(receipt),0)
    def test_overspend(self):
        l=self.claim(); self.s.reserve(l)
        with self.assertRaisesRegex(ValueError,'BUDGET_EXCEEDED'): self.s.settle(l,5)
        self.assertEqual(self.val(reservation.c.state),'held'); self.assertEqual(self.val(tenant_budget.c.spent),0)
    def test_replay(self):
        l=self.claim(); self.s.reserve(l); r=self.s.settle(l,4); self.assertEqual(self.s.settle(l,4),r)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'): self.s.settle(l,3)
        self.assertEqual(self.val(tenant_budget.c.spent),4); self.assertEqual(self.count(receipt),1)
    def test_tenant_competition(self):
        self.s.seed_task('t','n','b',10,1,7); a=self.claim(); b=self.s.claim('t','n','x'); self.assertTrue(self.s.reserve(a)); self.assertFalse(self.s.reserve(b)); self.assertIsNone(self.s.claim('t','n','x')); self.s.settle(a,4); self.assertEqual(self.val(tenant_budget.c.spent),4)
    def test_mission_competition(self):
        self.s.seed_tenant('other',100); self.s.seed_task('other','m','a',5,1,4); self.s.seed_task('other','m','b',5,1,4)
        a=self.s.claim('other','m','w'); b=self.s.claim('other','m','x'); self.assertTrue(self.s.reserve(a)); self.assertFalse(self.s.reserve(b)); self.s.settle(a,4)
    def test_expiry_releases_old_and_fences(self):
        a=self.claim(); self.s.reserve(a); self.now+=timedelta(seconds=11); b=self.claim(); self.assertGreater(b.fence,a.fence); self.assertTrue(self.s.reserve(b))
        with self.assertRaisesRegex(ValueError,'STALE'): self.s.settle(a,4)
        self.s.settle(b,4); self.assertEqual(self.count(reservation,reservation.c.state=='released'),1); self.assertEqual(self.count(receipt),1)
    def test_heartbeat(self):
        l=self.claim(); self.now+=timedelta(seconds=9); self.s.heartbeat(l,10); self.now+=timedelta(seconds=2); self.assertTrue(self.s.reserve(l)); self.s.settle(l,4)
    def test_cancel(self):
        l=self.claim(); self.s.reserve(l); self.s.cancel('t','m'); self.s.cancel('t','m')
        with self.assertRaisesRegex(ValueError,'MISSION_INACTIVE'): self.s.settle(l,4)
        self.assertEqual(self.val(reservation.c.state),'released'); self.assertEqual(self.count(receipt),0)
    def test_kill_persisted_and_tenant_isolated(self):
        l=self.claim(); self.s.reserve(l); self.s.seed_tenant('u',10); self.s.seed_task('u','m','a',10,1,2); self.s.kill('t'); self.s.kill('t')
        s=SyntheticStore(self.e,sqlite_lab=True); s.seed_tenant('t',10)
        for fn in [lambda:s.claim('t','m','w'),lambda:s.reserve(l),lambda:s.settle(l,4),lambda:s.seed_task('t','new','a',1,1,1)]:
            with self.assertRaisesRegex(ValueError,'LAB_DISABLED'): fn()
        self.assertEqual(self.val(reservation.c.state),'released'); self.assertEqual(s.tick('u','m','w'),'1:1')
    def test_fault_outbox_rollback(self):
        l=self.claim(); self.s.reserve(l); old=self.s._q._event
        def fail(*a):
            if a[3]=='CheckpointCommitted': raise RuntimeError('fault')
            return old(*a)
        self.s._q._event=fail
        with self.assertRaises(RuntimeError): self.s.settle(l,4)
        self.assertEqual(self.val(reservation.c.state),'held'); self.assertEqual(self.val(tenant_budget.c.spent),0); self.assertEqual(self.val(task.c.checkpoint),0); self.assertEqual(self.count(receipt),0)
        self.s._q._event=old; self.s.settle(l,4); self.assertEqual(self.count(receipt),1)
    def test_expiry_during_commit(self):
        l=self.claim(); self.s.reserve(l); old=self.s._q._event
        def expire(*a): old(*a); self.now+=timedelta(seconds=11)
        self.s._q._event=expire
        with self.assertRaisesRegex(ValueError,'STALE'): self.s.settle(l,4)
        self.assertEqual(self.count(receipt),0); self.assertEqual(self.val(reservation.c.state),'held')
    def test_immutable_plan(self):
        self.s.seed_task('t','m','a',10,2,4)
        with self.assertRaisesRegex(ValueError,'PLAN_IMMUTABLE'): self.s.seed_task('t','m','a',10,1,4)
    def test_thread_claim_single(self):
        gate=Barrier(8)
        def f(i): gate.wait(); return self.s.claim('t','m',str(i))
        with ThreadPoolExecutor(8) as e: rows=list(e.map(f,range(8)))
        self.assertEqual(sum(x is not None for x in rows),1)
    def test_thread_reservation_budget(self):
        self.s.seed_task('t','n','b',10,1,7); a=self.claim(); b=self.s.claim('t','n','x'); gate=Barrier(2)
        def f(l): gate.wait(); return self.s.reserve(l)
        with ThreadPoolExecutor(2) as e: results=list(e.map(f,[a,b]))
        self.assertEqual(sum(results),1); self.assertEqual(self.count(reservation,reservation.c.state=='held'),1)
    def test_thread_cancel_settle_linearizes(self):
        l=self.claim(); self.s.reserve(l); gate=Barrier(2)
        def settle():
            gate.wait()
            try: self.s.settle(l,4); return 'committed'
            except ValueError as e: self.assertIn('MISSION_INACTIVE',str(e)); return 'denied'
        def cancel(): gate.wait(); self.s.cancel('t','m')
        with ThreadPoolExecutor(2) as e:
            a=e.submit(settle); b=e.submit(cancel); result=a.result(); b.result()
        self.assertEqual(self.val(mission.c.state),'revoked'); self.assertEqual(self.count(receipt),int(result=='committed')); self.assertEqual(self.count(reservation,reservation.c.state=='held'),0)
    def test_process_resume(self):
        self.s.tick('t','m','one'); self.e.dispose()
        code="from sqlalchemy import create_engine; from worker_r04 import SyntheticStore; import sys; print(SyntheticStore(create_engine(sys.argv[1]),sqlite_lab=True).tick('t','m','two'))"
        r=subprocess.run([sys.executable,'-c',code,self.url],cwd=Path(__file__).parent,capture_output=True,text=True,check=True,timeout=10)
        self.assertEqual(r.stdout.strip(),'2:2'); self.assertEqual(self.count(receipt),2); self.assertEqual(self.val(task.c.state),'done')
    def test_crash_after_reservation(self):
        code="import os,sys; from sqlalchemy import create_engine; from worker_r04 import SyntheticStore; s=SyntheticStore(create_engine(sys.argv[1]),sqlite_lab=True); l=s.claim('t','m','crash',ttl=1); assert s.reserve(l); os._exit(73)"
        r=subprocess.run([sys.executable,'-c',code,self.url],cwd=Path(__file__).parent,timeout=10)
        self.assertEqual(r.returncode,73); self.assertEqual(self.val(reservation.c.state),'held'); self.assertEqual(self.count(receipt),0)
        self.now=datetime.now(timezone.utc)+timedelta(seconds=2); l=self.claim(); self.assertEqual(l.fence,2); self.assertTrue(self.s.reserve(l)); self.s.settle(l,4)
        self.assertEqual(self.count(reservation,reservation.c.state=='released'),1); self.assertEqual(self.count(receipt),1)
    def test_no_unregistered_plan(self):
        with self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): self.s._q.create_mission('t','legacy',2)
        self.assertEqual(self.count(mission,mission.c.mission=='legacy'),0)
    def test_outbox_cursor_replay(self):
        self.s.tick('t','m','w'); a=self.s.outbox_page('t','m'); self.assertEqual(a,self.s.outbox_page('t','m'))
        last=a[-1]['seq']; self.s.tick('t','m','w'); b=self.s.outbox_page('t','m',last)
        self.assertTrue(b); self.assertEqual([x['seq'] for x in a+b],list(range(1,len(a+b)+1)))
        self.assertEqual(b[-1]['kind'],'WorkCompleted')
        self.s.cancel('t','m')
        with self.assertRaisesRegex(ValueError,'MISSION_INACTIVE'): self.s.outbox_page('t','m')
    def test_legacy_tenant_cannot_adopt(self):
        self.s._q.configure_tenant('legacy',10); self.s._q.create_mission('legacy','m',10)
        with self.assertRaisesRegex(ValueError,'EXCLUSIVE_R04_TENANT_REQUIRED'): self.s.seed_tenant('legacy',10)
    def test_kill_does_not_revoke_unregistered_mission(self):
        # Deliberately inject historical inconsistent state via raw SQL, not supported API.
        with self.e.begin() as db: db.execute(mission.insert().values(tenant='t',mission='legacy',budget=2,spent=0,state='active'))
        self.s.kill('t')
        self.assertEqual(self.val(mission.c.state,mission.c.mission=='legacy'),'active')
        with self.assertRaisesRegex(ValueError,'R04_EXCLUSIVE_TENANT'): self.s._q.revoke('t','legacy')
    def test_alembic_offline(self):
        buf=io.StringIO(); op=Operations(MigrationContext.configure(dialect_name='postgresql',opts={'as_sql':True,'output_buffer':buf})); migration.upgrade(op); migration.downgrade(op)
        sql=buf.getvalue(); self.assertIn('CREATE TABLE dg07_r04_reservation',sql); self.assertIn('DROP TABLE dg07_r04_reservation',sql); self.assertNotIn('DROP TABLE dg07_task;',sql)
    def test_schema_pg(self):
        ddl=str(CreateTable(reservation).compile(dialect=postgresql.dialect())); self.assertIn('FOREIGN KEY(tenant, mission, task)',ddl); self.assertIn('actual <= amount',ddl)

if __name__=='__main__': unittest.main()

import tempfile, unittest, subprocess, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from sqlalchemy import create_engine, select, func, event
from sqlalchemy.dialects import postgresql
from pg_queue import Queue, metadata, tenant_budget, mission, task, receipt, outbox
from worker_r03 import LabMission, LabWorker

class TestWorker(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.url='sqlite:///'+self.tmp.name+'/queue.db'
        self.e=create_engine(self.url); self.addCleanup(self.e.dispose)
        @event.listens_for(self.e,'connect')
        def fk(conn,rec): conn.execute('PRAGMA foreign_keys=ON')
        metadata.create_all(self.e)
        self.now=datetime(2026,11,27,tzinfo=timezone.utc)
        self.q=Queue(self.e,sqlite_lab=True,clock=lambda:self.now,enforce_tenant_budget=True)
        self.q.configure_tenant('t',10); self.q.create_mission('t','m',10); self.q.submit('t','m','a',1)
        self.spec=LabMission('t','m',4,2)
        self.w=LabWorker(self.q,'w',authorize=lambda t,m:True)
    def spent(self):
        with self.e.connect() as db: return db.scalar(select(tenant_budget.c.spent).where(tenant_budget.c.tenant=='t'))
    def test_progress_releases_atomically(self):
        self.assertEqual([self.w.tick(self.spec) for _ in range(5)],['CHECKPOINT']*3+['DONE','IDLE']); self.assertEqual(self.spent(),8)
        self.assertEqual([self.q.read_receipt('t','m','a',i)['cost'] for i in range(1,5)],[2]*4)
    def test_tenant_budget_across_missions(self):
        for _ in range(4): self.w.tick(self.spec)
        self.q.create_mission('t','m2',10); self.q.submit('t','m2','b')
        self.assertEqual(self.w.tick(LabMission('t','m2',1,3)),'APPROVAL_REQUIRED'); self.assertEqual(self.spent(),8)
        self.assertIn('TENANT_BUDGET_EXCEEDED',self.q.events('t','m2')[-1]['payload']); self.assertIsNone(self.q.read_receipt('t','m2','b',1))
    def test_deny_sensitive_before_claim(self):
        self.q.claim=lambda *a: self.fail('claim called')
        for c in ('confidential','restricted','public'):
            self.assertEqual(self.w.tick(LabMission('t','m',1,1,c)),'DENIED')
        self.assertEqual(LabWorker(self.q,'w').tick(self.spec),'DENIED')
    def test_revoked_before_commit(self):
        old=self.q.complete
        def revoke(*a,**kw): self.q.revoke('t','m'); return old(*a,**kw)
        self.q.complete=revoke
        with self.assertRaisesRegex(ValueError,'STALE'): self.w.tick(self.spec)
        self.assertEqual(self.spent(),0); self.assertIsNone(self.q.read_receipt('t','m','a',1))
    def test_expired_before_commit(self):
        old=self.q.complete
        def expire(*a,**kw): self.now+=timedelta(seconds=31); return old(*a,**kw)
        self.q.complete=expire
        with self.assertRaisesRegex(ValueError,'STALE'): self.w.tick(self.spec)
        self.assertEqual(self.spent(),0)
    def test_replay_does_not_charge_tenant(self):
        l=self.q.claim('t','m','w'); r=self.q.complete(l,1,3,True); self.assertEqual(self.q.complete(l,1,3,True),r); self.assertEqual(self.spent(),3)
    def test_replay_cannot_change_yield_policy(self):
        l=self.q.claim('t','m','w'); rid=self.q.complete(l,1,2,yield_after=True)
        self.assertEqual(self.q.complete(l,1,2,yield_after=True),rid)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'): self.q.complete(l,1,2)
        self.assertEqual(self.spent(),2)
    def test_outbox_fault_reverts_tenant_and_checkpoint(self):
        old=self.q._event
        def broken(db,t,m,k,p):
            if k=='CheckpointCommitted': raise RuntimeError('fault')
            return old(db,t,m,k,p)
        self.q._event=broken
        with self.assertRaises(RuntimeError): self.w.tick(self.spec)
        self.assertEqual(self.spent(),0); self.assertIsNone(self.q.read_receipt('t','m','a',1))
        with self.e.connect() as db: self.assertEqual(db.scalar(select(task.c.checkpoint)),0)
    def test_process_restart(self):
        self.assertEqual(self.w.tick(self.spec),'CHECKPOINT'); self.e.dispose()
        code="from pg_queue import Queue; from worker_r03 import LabWorker,LabMission; from sqlalchemy import create_engine; import sys; q=Queue(create_engine(sys.argv[1]),sqlite_lab=True,enforce_tenant_budget=True); print(LabWorker(q,'second',authorize=lambda t,m:True).tick(LabMission('t','m',4,2)))"
        r=subprocess.run([sys.executable,'-c',code,self.url],cwd=Path(__file__).parent,capture_output=True,text=True,check=True,timeout=10)
        self.assertEqual(r.stdout.strip(),'CHECKPOINT'); self.assertEqual(self.spent(),4); self.assertIsNotNone(self.q.read_receipt('t','m','a',2))
    def test_missing_quota(self):
        with self.assertRaisesRegex(ValueError,'TENANT_BUDGET_REQUIRED'): self.q.create_mission('other','m',1)
        with self.assertRaisesRegex(ValueError,'IMMUTABLE'): self.q.configure_tenant('t',11)
    def test_recheck_authorization(self):
        decisions=iter([True,False]); w=LabWorker(self.q,'w',authorize=lambda *a:next(decisions)); self.assertEqual(w.tick(self.spec),'DENIED'); self.assertEqual(self.spent(),0)
    def test_tenant_lock_sql(self):
        sql=str(select(tenant_budget).where(tenant_budget.c.tenant=='t').with_for_update().compile(dialect=postgresql.dialect())); self.assertIn('FOR UPDATE',sql)
    def test_separate_tenant(self):
        self.q.configure_tenant('other',10); self.q.create_mission('other','m',10); self.q.submit('other','m','a'); self.assertEqual(self.w.tick(LabMission('other','m',1,9)),'DONE'); self.assertEqual(self.spent(),0)

if __name__=='__main__': unittest.main()

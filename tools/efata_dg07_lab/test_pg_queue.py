import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from sqlalchemy import create_engine, event, select, func, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pg_queue import Queue, metadata, mission, task, receipt, outbox, claim_statement
import alembic_proposal

class TestQueue(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.url='sqlite:///'+self.tmp.name+'/queue.db'
        self.engine=create_engine(self.url)
        self.addCleanup(self.engine.dispose)
        @event.listens_for(self.engine,'connect')
        def fk(conn,record): conn.execute('PRAGMA foreign_keys=ON')
        metadata.create_all(self.engine)
        self.now=datetime(2026,11,27,tzinfo=timezone.utc)
        self.q=Queue(self.engine,sqlite_lab=True,clock=lambda:self.now)
        self.q.create_mission('t','m',10); self.q.submit('t','m','a')
    def state(self):
        with self.engine.connect() as db: return db.execute(select(mission).where(mission.c.tenant=='t',mission.c.mission=='m')).mappings().one()
    def lease(self): return self.q.claim('t','m','w',10)
    def test_reopen_checkpoint(self):
        l=self.lease(); self.q.complete(l,1,2); self.engine.dispose()
        self.now+=timedelta(seconds=11)
        other=create_engine(self.url); self.addCleanup(other.dispose)
        q=Queue(other,sqlite_lab=True,clock=lambda:self.now)
        l2=q.claim('t','m','w2'); self.assertEqual(l2.checkpoint,1); self.assertGreater(l2.fence,l.fence)
        self.assertEqual(q.read_receipt('t','m','a',1)['cost'],2)
        with self.assertRaisesRegex(ValueError,'STALE'): q.complete(l,2,1)
        q.complete(l2,2,3,True); self.assertEqual(self.state()['spent'],5)
    def test_replay_once(self):
        l=self.lease(); rid=self.q.complete(l,1,3,True); n=len(self.q.events('t','m'))
        self.assertEqual(self.q.complete(l,1,3,True),rid); self.assertEqual(self.state()['spent'],3); self.assertEqual(len(self.q.events('t','m')),n)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'): self.q.complete(l,1,4,True)
    def test_heartbeat(self):
        l=self.lease(); self.now+=timedelta(seconds=9); self.q.heartbeat(l,10); self.now+=timedelta(seconds=2)
        self.assertIsNone(self.q.claim('t','m','w2')); self.q.complete(l,1,1)
    def test_expired_heartbeat(self):
        l=self.lease(); self.now+=timedelta(seconds=10)
        with self.assertRaisesRegex(ValueError,'STALE'): self.q.heartbeat(l)
    def test_budget_across_tasks(self):
        l=self.lease(); self.q.complete(l,1,7,True); self.q.submit('t','m','b'); b=self.lease()
        self.assertIsNone(self.q.complete(b,1,4)); self.assertEqual(self.state()['spent'],7); self.assertEqual(self.state()['state'],'approval_required')
        self.assertIsNone(self.lease()); self.assertIsNone(self.q.read_receipt('t','m','b',1)); self.assertEqual(self.q.events('t','m')[-1]['kind'],'ApprovalRequested')
        with self.assertRaisesRegex(ValueError,'STALE'): self.q.heartbeat(b)
    def test_revoke(self):
        l=self.lease(); self.q.revoke('t','m'); n=len(self.q.events('t','m')); self.q.revoke('t','m'); self.assertEqual(n,len(self.q.events('t','m')))
        with self.assertRaisesRegex(ValueError,'STALE'): self.q.complete(l,1,0)
        self.assertIsNone(self.lease())
    def test_retry_bounded(self):
        for i in range(3):
            l=self.lease(); self.q.fail(l,'TRANSIENT',2); self.assertIsNone(self.lease()); self.now+=timedelta(seconds=2)
        self.assertIsNone(self.lease()); self.assertIn('false',self.q.events('t','m')[-1]['payload'])
    def test_expiry_exhaustion(self):
        for i in range(3):
            self.assertIsNotNone(self.lease()); self.now+=timedelta(seconds=11)
        self.assertIsNone(self.lease()); self.assertIn('LEASE_EXHAUSTED',self.q.events('t','m')[-1]['payload'])
    def test_tenant_scope(self):
        self.q.create_mission('other','m',20); self.q.submit('other','m','a'); self.q.complete(self.lease(),1,2,True)
        self.assertIsNone(self.q.read_receipt('other','m','a',1)); self.assertEqual(len(self.q.events('other','m')),2)
    def test_rollback(self):
        l=self.lease(); original=self.q._event
        def broken(*args): raise RuntimeError('fault injection')
        self.q._event=broken
        with self.assertRaises(RuntimeError): self.q.complete(l,1,5,True)
        self.q._event=original; self.assertEqual(self.state()['spent'],0); self.assertIsNone(self.q.read_receipt('t','m','a',1)); self.q.complete(l,1,5,True)
    def test_validation(self):
        with self.assertRaises(ValueError): self.q.complete(self.lease(),1,True)
        with self.assertRaises(ValueError): self.q.create_mission('t','m',11)
        with self.assertRaises(ValueError): Queue(self.engine)
    def test_idempotent_submit(self):
        n=len(self.q.events('t','m')); self.q.submit('t','m','a'); self.assertEqual(n,len(self.q.events('t','m')))
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'): self.q.submit('t','m','a',4)
    def test_outbox_cursor(self):
        self.q.complete(self.lease(),1,0,True); es=self.q.events('t','m'); self.assertEqual([x['seq'] for x in es],list(range(1,len(es)+1))); self.assertEqual(self.q.events('t','m',2),es[2:])

class TestPostgresOffline(unittest.TestCase):
    def test_lock_sql(self):
        sql=str(claim_statement('t','m',datetime.now(timezone.utc)).compile(dialect=postgresql.dialect()))
        self.assertIn('FOR UPDATE SKIP LOCKED',sql); self.assertIn('dg07_task.tenant',sql)
    def test_alembic_offline(self):
        buf=StringIO(); ctx=MigrationContext.configure(dialect_name='postgresql',opts={'as_sql':True,'output_buffer':buf}); op=Operations(ctx)
        alembic_proposal.upgrade(op); alembic_proposal.downgrade(op); sql=buf.getvalue()
        for name in ('mission','task','receipt','outbox'):
            self.assertIn('CREATE TABLE dg07_'+name,sql); self.assertIn('DROP TABLE dg07_'+name,sql)
        self.assertIn('FOREIGN KEY(tenant, mission, task)',sql)

if __name__=='__main__': unittest.main()

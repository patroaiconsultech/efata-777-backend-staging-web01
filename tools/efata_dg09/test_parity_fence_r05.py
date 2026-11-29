import unittest, tempfile
from pathlib import Path
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import text
from cutover_rehearsal import Rehearsal, copy_db
from schema_restore_lab import LabError
from parity_fence_r05 import tenant_receipt, verify_parity, FenceLab, pg_preflight, PARENT

class ParityFenceTests(unittest.TestCase):
    def setUp(self):
        self.lab=Rehearsal(); self.addCleanup(self.lab.close)
        self.temp=tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'fence.sqlite'; self.f=FenceLab(self.path)
    def receipts(self):
        copy_db(self.lab.blue,self.lab.green); self.lab.green_blobs=dict(self.lab.blobs)
        return tenant_receipt(self.lab.blue,self.lab.blobs),tenant_receipt(self.lab.green,self.lab.green_blobs)
    def test_tenant_restore(self):
        a,b=self.receipts(); self.assertEqual(len(verify_parity(a,b)),64); self.assertEqual(set(a.tenant_hashes),{'t1','t2'}); self.assertIn('users',a.global_hashes['tables']); self.assertEqual(len(a.blob_hashes),4); self.assertFalse(a.cutover_allowed)
    def test_tenant_drift(self):
        a,b=self.receipts()
        with self.lab.green.begin() as c:c.execute(text("UPDATE billing_wallets SET balance_usd=99 WHERE tenant_id='t2'"))
        b=tenant_receipt(self.lab.green,self.lab.green_blobs); self.assertEqual(a.tenant_hashes['t1'],b.tenant_hashes['t1']); self.assertNotEqual(a.tenant_hashes['t2'],b.tenant_hashes['t2'])
        with self.assertRaisesRegex(LabError,'TENANT_PARITY'):verify_parity(a,b)
    def test_global_drift(self):
        a,b=self.receipts()
        with self.lab.green.begin() as c:c.execute(text("UPDATE users SET display_name='changed' WHERE id='u1'"))
        b=tenant_receipt(self.lab.green,self.lab.green_blobs); self.assertNotEqual(a.global_hashes,b.global_hashes)
        with self.assertRaises(LabError):verify_parity(a,b)
    def test_blob_corruption(self):
        a,b=self.receipts(); self.lab.green_blobs['lab/a']=b'changed'
        with self.assertRaises(LabError):tenant_receipt(self.lab.green,self.lab.green_blobs)
    def test_reject_forged_approval_and_wrong_parent(self):
        a,b=self.receipts()
        for bad in (replace(b,cutover_allowed=True),replace(b,source_sha256='0'*64),replace(b,security_gate='PASS')):
            with self.assertRaisesRegex(LabError,'RECEIPT_SCOPE'):verify_parity(bad,bad)
    def test_restart_and_stale_epoch(self):
        a,b=self.receipts(); self.assertEqual(self.f.write(1,'first'),1); w=self.f.freeze(1)
        restart=FenceLab(self.path); self.assertEqual(restart.state(),(2,1,'FROZEN'))
        for e in (1,2):
            with self.assertRaisesRegex(LabError,'STALE_OR_FROZEN'):restart.write(e,'late')
        self.assertFalse(restart.switch_read_only(w,a,b)['cutover_allowed']); e=restart.rollback(w,a,b); self.assertEqual(e,3)
        with self.assertRaises(LabError):restart.write(1,'stale')
        self.assertEqual(restart.write(3,'resumed'),2)
    def test_concurrent_writers_vs_freeze(self):
        def write(i):
            try:return self.f.write(1,str(i))
            except LabError:return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs=[pool.submit(write,i) for i in range(24)]; freeze=pool.submit(self.f.freeze,1); jobs += [pool.submit(write,i) for i in range(24,48)]
            w=freeze.result(); committed=sorted(x for j in jobs if (x:=j.result()) is not None)
        self.assertEqual(committed,list(range(1,w[1]+1))); self.assertEqual(self.f.state(),(w[0],w[1],'FROZEN'))
    def test_failed_switch_and_rollback_keep_fence(self):
        a,b=self.receipts(); w=self.f.freeze(1)
        with self.assertRaises(LabError):self.f.switch_read_only((w[0],w[1]+1),a,b)
        with self.assertRaises(LabError):self.f.switch_read_only(w,a,replace(b,schema_sha256='bad'))
        self.assertEqual(self.f.state()[2],'FROZEN'); self.f.switch_read_only(w,a,b)
        with self.assertRaises(LabError):self.f.rollback(w,a,replace(a,schema_sha256='bad'))
        self.assertEqual(self.f.state()[2],'GREEN_READ_ONLY')
    def test_preflight_never_authorizes(self):
        p=pg_preflight(); self.assertEqual(p['production'],'DENY'); self.assertEqual(p['migrations'],'NOT_RUN')

class WorkerR04Consumer(unittest.TestCase):
    def test_restored_reservation_and_outbox(self):
        from sqlalchemy import create_engine, event, select
        from sqlalchemy.pool import StaticPool
        from pg_queue import metadata, tenant_budget, receipt
        from worker_r04 import SyntheticStore, extra, reservation
        from schema_restore_lab import STAMP
        def engine():
            e=create_engine('sqlite:///:memory:',poolclass=StaticPool)
            @event.listens_for(e,'connect')
            def fk(db,_): db.execute('PRAGMA foreign_keys=ON')
            self.addCleanup(e.dispose); metadata.create_all(e); extra.create_all(e); return e
        blue,green=engine(),engine(); store=SyntheticStore(blue,sqlite_lab=True,clock=lambda:STAMP)
        store.seed_tenant('t1',10); store.seed_task('t1','m','task',10,2,4)
        store.seed_tenant('t2',10); store.seed_task('t2','m','task',10,1,2)
        l=store.claim('t1','m','w'); store.reserve(l); expected=store.outbox_page('t1','m'); copy_db(blue,green)
        restored=SyntheticStore(green,sqlite_lab=True,clock=lambda:STAMP)
        self.assertEqual(restored.outbox_page('t1','m'),expected)
        with green.connect() as c:self.assertEqual(c.execute(select(reservation.c.state)).scalar_one(),'held')
        rid=restored.settle(l,3); self.assertEqual(restored.settle(l,3),rid)
        with green.connect() as c:
            self.assertEqual(c.execute(select(tenant_budget.c.spent).where(tenant_budget.c.tenant=='t1')).scalar_one(),3)
            self.assertEqual(c.execute(select(tenant_budget.c.spent).where(tenant_budget.c.tenant=='t2')).scalar_one(),0)
            self.assertEqual(len(c.execute(select(receipt)).all()),1)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'):restored.settle(l,4)
        with blue.connect() as c:self.assertEqual(c.execute(select(reservation.c.state)).scalar_one(),'held')
        # Independent clone only; no simultaneous source/target workers are authorized.

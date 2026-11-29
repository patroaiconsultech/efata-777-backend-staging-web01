import unittest
from pathlib import Path
from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable
from orkio_v2.models import Base
from schema_restore_lab import LabError
from cutover_rehearsal import Rehearsal, capture, run, schema_plan

class CutoverTests(unittest.TestCase):
    def setUp(self):
        self.lab=Rehearsal(); self.addCleanup(self.lab.close)
    def mutate(self,engine,sql):
        with engine.begin() as c: c.execute(text(sql))
    def frozen(self):
        self.lab.write('new committed'); w=self.lab.freeze(); self.lab.restore(w); return w
    def test_full_fixture(self):
        r=run(); self.assertEqual((r['rows'],r['populated_tables'],len(r['parity']['blob_hashes'])),(51,38,4)); self.assertFalse(r['cut_receipt']['cutover_allowed']); self.assertTrue(r['rollback_parity'])
    def test_chain_and_pg_ddl(self):
        r=schema_plan(Path(__file__).resolve().parents[2]); self.assertEqual(len(r['revisions']),16); self.assertEqual(len(r['orm_ddl_sha256']),38); self.assertEqual(r['migration_execution'],'NOT_RUN')
    def test_invalid_invitation_duration(self):
        self.mutate(self.lab.blue,'UPDATE thread_invitations SET access_duration_hours=8761')
        with self.assertRaisesRegex(LabError,'INVITATION_DURATION'): capture(self.lab.blue,self.lab.blobs)
    def test_write_fence(self):
        w=self.frozen()
        with self.assertRaisesRegex(LabError,'WRITER_FENCED'): self.lab.write('late')
        self.lab.switch_read_only(w)
        with self.assertRaisesRegex(LabError,'WRITER_FENCED'): self.lab.write('late')
    def test_stale_watermark(self):
        w=self.frozen()
        with self.assertRaisesRegex(LabError,'STALE_WATERMARK'): self.lab.restore(w-1)
        with self.assertRaisesRegex(LabError,'CUTOVER_STATE'): self.lab.switch_read_only(True)
    def test_switch_before_restore(self):
        w=self.lab.freeze()
        with self.assertRaisesRegex(LabError,'CUTOVER_STATE'): self.lab.switch_read_only(w)
    def test_replay_and_rollback(self):
        w=self.frozen(); p=self.lab.restore(w); self.assertEqual(p,self.lab.restore(w)); self.lab.switch_read_only(w); self.lab.rollback(); self.assertEqual(p,capture(self.lab.blue,self.lab.blobs)); self.lab.write('after rollback'); self.assertEqual(self.lab.seq,w+1)
    def test_green_changed(self):
        w=self.frozen(); self.mutate(self.lab.green,"UPDATE native_sessions SET revoked_at=NULL")
        with self.assertRaisesRegex(LabError,'PARITY_CHANGED'): self.lab.switch_read_only(w)
        self.lab.abort_before_switch(); self.lab.write('safe after abort')
    def test_schema_changed(self):
        w=self.frozen(); self.mutate(self.lab.green,'CREATE INDEX lab_extra_index ON messages(content)')
        with self.assertRaisesRegex(LabError,'PARITY_CHANGED'): self.lab.switch_read_only(w)
    def test_blue_out_of_band(self):
        w=self.frozen(); self.mutate(self.lab.blue,"UPDATE messages SET content='out of band'")
        with self.assertRaisesRegex(LabError,'PARITY_CHANGED'): self.lab.switch_read_only(w)
    def test_derivative_corruption(self):
        w=self.frozen(); self.lab.green_blobs['lab/derived']=b'corrupt'
        with self.assertRaisesRegex(LabError,'DERIVATIVE_BLOB'): self.lab.switch_read_only(w)
    def test_derivative_scope(self):
        self.mutate(self.lab.blue,"UPDATE knowledge_document_derivatives SET tenant_id='t2'")
        with self.assertRaisesRegex(LabError,'DERIVATIVE_TENANT'): capture(self.lab.blue,self.lab.blobs)
    def test_chunk_hash(self):
        self.mutate(self.lab.blue,"UPDATE knowledge_document_chunks SET text_sha256='fake'")
        with self.assertRaisesRegex(LabError,'CHUNK_HASH'): capture(self.lab.blue,self.lab.blobs)
    def test_chunk_bounds(self):
        self.mutate(self.lab.blue,'UPDATE knowledge_document_chunks SET byte_end=999')
        with self.assertRaisesRegex(LabError,'DERIVATIVE_RANGE'): capture(self.lab.blue,self.lab.blobs)
    def test_section_scope(self):
        self.mutate(self.lab.blue,"UPDATE knowledge_document_sections SET tenant_id='t2'")
        with self.assertRaisesRegex(LabError,'DERIVATIVE_SCOPE'): capture(self.lab.blue,self.lab.blobs)
    def test_extra_blob(self):
        self.lab.blobs['extra']=b'extra'
        with self.assertRaisesRegex(LabError,'OBJECT_COVERAGE'): capture(self.lab.blue,self.lab.blobs)
    def test_failed_restore_cannot_switch(self):
        w=self.frozen(); self.lab.blobs['lab/derived']=b'broken'
        with self.assertRaisesRegex(LabError,'DERIVATIVE_BLOB'): self.lab.restore(w)
        with self.assertRaisesRegex(LabError,'CUTOVER_STATE'): self.lab.switch_read_only(w)
    def test_rollback_detects_blue_drift(self):
        w=self.frozen(); self.lab.switch_read_only(w); self.mutate(self.lab.blue,"UPDATE messages SET content='drift'")
        with self.assertRaisesRegex(LabError,'BLUE_CHANGED'): self.lab.rollback()

class DG07ConsumerTests(unittest.TestCase):
    """Read-only receipt parity and stale fence behavior on actual R03 DG07 lab queue.
    Separate synthetic store; no cross-store atomic snapshot is claimed.
    """
    def test_receipt_restore_and_replay(self):
        from tools.efata_dg07_lab.pg_queue import Queue, metadata, mission
        from sqlalchemy import create_engine, select
        from sqlalchemy.pool import StaticPool
        from cutover_rehearsal import copy_db
        from schema_restore_lab import STAMP
        blue=create_engine('sqlite:///:memory:',poolclass=StaticPool); green=create_engine('sqlite:///:memory:',poolclass=StaticPool)
        self.addCleanup(blue.dispose); self.addCleanup(green.dispose)
        metadata.create_all(blue); metadata.create_all(green)
        q=Queue(blue,sqlite_lab=True,clock=lambda:STAMP); q.create_mission('t1','m',10); q.submit('t1','m','task'); lease=q.claim('t1','m','worker'); rid=q.complete(lease,1,3,True)
        expected=q.read_receipt('t1','m','task',1); events=q.events('t1','m'); copy_db(blue,green)
        restored=Queue(green,sqlite_lab=True,clock=lambda:STAMP)
        self.assertEqual(expected,restored.read_receipt('t1','m','task',1)); self.assertEqual(events,restored.events('t1','m')); self.assertIsNone(restored.read_receipt('t2','m','task',1))
        self.assertEqual(rid,restored.complete(lease,1,3,True)); self.assertEqual(events,restored.events('t1','m'))
        with green.connect() as db: self.assertEqual(db.execute(select(mission.c.spent)).scalar_one(),3)
        with self.assertRaisesRegex(ValueError,'IDEMPOTENCY'): restored.complete(lease,1,4,True)

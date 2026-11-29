"""EFATA-DG09 R03 focused real ORM schema laboratory tests."""
import unittest
from contextlib import closing
from sqlalchemy import text
from schema_restore_lab import make_lab,populate,receipt,run,LabError,raw

class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.engine=make_lab();self.addCleanup(self.engine.dispose)
        self.blobs=populate(self.engine)
    def capture(self):
        with closing(raw(self.engine)) as db:
            return receipt(db.driver_connection,self.blobs)
    def change(self,sql):
        with self.engine.begin() as conn: conn.execute(text(sql))
    def test_all_schema_tables(self):
        r=run();self.assertEqual(len(r['counts']),38);self.assertEqual(r['rows'],30);self.assertEqual(r['populated_tables'],17)
    def test_restore_replay(self):
        r=run();self.assertTrue(r['restore_parity']);self.assertTrue(r['replay_parity']);self.assertFalse(r['cutover_allowed'])
    def test_null_vs_false(self):
        a=self.capture();self.change("UPDATE thread_participants SET can_read_messages=0 WHERE id='p1'");self.assertNotEqual(a,self.capture())
    def test_json_empty_vs_null(self):
        a=self.capture();self.change("UPDATE thread_participants SET allowed_agent_ids='[]' WHERE id='p1'");self.assertNotEqual(a,self.capture())
    def test_sql_null_vs_json_null(self):
        a=self.capture();self.change("UPDATE thread_participants SET allowed_agent_ids=NULL WHERE id='p1'");self.assertNotEqual(a,self.capture())
    def test_guest_active_change(self):
        a=self.capture();self.change("UPDATE thread_participants SET active=1 WHERE id='p3'");self.assertNotEqual(a,self.capture())
    def test_expiry_change(self):
        a=self.capture();self.change("UPDATE thread_participants SET access_expires_at=NULL WHERE id='p1'");self.assertNotEqual(a,self.capture())
    def test_billing_balance_change(self):
        a=self.capture();self.change("UPDATE billing_wallets SET balance_usd=12.3457 WHERE id='w1'");self.assertNotEqual(a,self.capture())
    def test_cross_tenant_ledger(self):
        self.change("UPDATE billing_wallet_ledger SET wallet_id='w2' WHERE id='l1'")
        with self.assertRaisesRegex(LabError,'BILLING_ACTOR_MISMATCH'):self.capture()
    def test_cross_tenant_checkout(self):
        self.change("UPDATE billing_transactions SET checkout_id='co2' WHERE id='tx1'")
        with self.assertRaisesRegex(LabError,'BILLING_ACTOR_MISMATCH'):self.capture()
    def test_cross_tenant_message(self):
        self.change("UPDATE messages SET thread_id='th2'")
        with self.assertRaisesRegex(LabError,'THREAD_TENANT_MISMATCH'):self.capture()
    def test_cross_tenant_selection(self):
        self.change("UPDATE knowledge_document_selections SET tenant_id='t2'")
        with self.assertRaisesRegex(LabError,'DOCUMENT_TENANT_MISMATCH'):self.capture()
    def test_document_owner(self):
        self.change("UPDATE knowledge_document_selections SET user_id='u2'")
        with self.assertRaisesRegex(LabError,'DOCUMENT_OWNER_MISMATCH'):self.capture()
    def test_blob_corruption(self):
        self.blobs['lab/c']=b'corrupt'
        with self.assertRaisesRegex(LabError,'BLOB_HASH_MISMATCH'):self.capture()
    def test_blob_missing(self):
        del self.blobs['lab/a']
        with self.assertRaisesRegex(LabError,'BLOB_HASH_MISMATCH'):self.capture()
    def test_blob_extra(self):
        self.blobs['lab/extra']=b'additional'
        with self.assertRaisesRegex(LabError,'BLOB_COVERAGE'):self.capture()
    def test_classification_and_purpose(self):
        a=self.capture();self.change("UPDATE knowledge_documents SET classification='internal', allowed_purposes='[]'")
        self.assertNotEqual(a,self.capture())
    def test_ledger_duplicate_constraint(self):
        from sqlalchemy.exc import IntegrityError
        with self.assertRaises(IntegrityError):self.change("UPDATE billing_wallet_ledger SET tenant_id='t1' WHERE id='l2'")
    def test_schema_missing_table(self):
        self.change('DROP TABLE native_auth_throttles')
        with self.assertRaisesRegex(LabError,'SCHEMA_COVERAGE'):self.capture()

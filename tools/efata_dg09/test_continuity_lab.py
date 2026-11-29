"""EFATA-DG09 synthetic tests; no network or app DB."""
import unittest
from contextlib import closing
from copy import deepcopy
from continuity_lab import (fixture, fingerprint, transfer, open_lab, snapshot, run, ContinuityError, canonical)

class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.rows,self.blobs=fixture()
        self.db=open_lab(); self.addCleanup(self.db.close)
    def test_full_rehearsal(self):
        result=run(); self.assertEqual(result['rerun_inserted'],0); self.assertTrue(result['restored'])
    def test_parity(self):
        transfer(self.rows,self.blobs,self.db)
        self.assertEqual(fingerprint(*snapshot(self.db)),fingerprint(self.rows,self.blobs))
    def test_acl_null_false_expiry(self):
        transfer(self.rows,self.blobs,self.db)
        p=snapshot(self.db)[0]['thread_participants'][0]
        self.assertIsNone(p['allowed_agent_ids']); self.assertIsNone(p['can_read_messages']); self.assertIs(p['can_write_messages'],False)
        self.assertEqual(p['access_expires_at'],'2026-01-02T00:00:00Z')
    def test_cross_tenant_thread(self):
        self.rows['messages'][0]['thread_id']='th2'
        with self.assertRaisesRegex(ContinuityError,'THREAD_TENANT_MISMATCH'): transfer(self.rows,self.blobs,self.db)
    def test_cross_tenant_participant(self):
        self.rows['thread_participants'][0]['user_id']='u2'
        with self.assertRaisesRegex(ContinuityError,'PARTICIPANT_MEMBERSHIP'): transfer(self.rows,self.blobs,self.db)
    def test_missing_acl(self):
        del self.rows['thread_participants'][0]['access_expires_at']
        with self.assertRaisesRegex(ContinuityError,'ACL_FIELD_MISSING'): transfer(self.rows,self.blobs,self.db)
    def test_external_acl_fail_closed(self):
        self.rows['thread_participants'][0]['membership_type']='external'
        with self.assertRaisesRegex(ContinuityError,'EXTERNAL_ACL_NOT_MODELED'): transfer(self.rows,self.blobs,self.db)
    def test_orphan_user(self):
        self.rows['memberships'][0]['user_id']='missing'
        with self.assertRaisesRegex(ContinuityError,'USER_ORPHAN'): transfer(self.rows,self.blobs,self.db)
    def test_duplicate_id(self):
        self.rows['messages'].append(deepcopy(self.rows['messages'][0]))
        with self.assertRaisesRegex(ContinuityError,'INVALID_OR_DUPLICATE_ID'): transfer(self.rows,self.blobs,self.db)
    def test_duplicate_payment(self):
        self.rows['billing_transactions'].append(dict(self.rows['billing_transactions'][0],id='tx2'))
        with self.assertRaisesRegex(ContinuityError,'DUPLICATE_BUSINESS_KEY'): transfer(self.rows,self.blobs,self.db)
    def test_blob_tamper(self):
        self.blobs['synthetic/a']=b'tampered'
        with self.assertRaisesRegex(ContinuityError,'BLOB_MISSING_OR_HASH_MISMATCH'): transfer(self.rows,self.blobs,self.db)
    def test_blob_size(self):
        self.rows['attachments'][0]['size_bytes']+=1
        with self.assertRaisesRegex(ContinuityError,'BLOB_SIZE_MISMATCH'): transfer(self.rows,self.blobs,self.db)
    def test_conflict_rolls_back_new_rows(self):
        bad=dict(self.rows['messages'][0],content='conflict')
        self.db.execute('INSERT INTO records VALUES (?,?,?)',('messages',bad['id'],canonical(bad))); self.db.commit()
        with self.assertRaisesRegex(ContinuityError,'TARGET_ROW_CONFLICT'): transfer(self.rows,self.blobs,self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM records').fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM blobs').fetchone()[0],0)
    def test_extra_target_row_rejected(self):
        self.db.execute('INSERT INTO records VALUES (?,?,?)',('users','extra',canonical({'id':'extra'}))); self.db.commit()
        with self.assertRaisesRegex(ContinuityError,'PARITY_FAILED'): transfer(self.rows,self.blobs,self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM records').fetchone()[0],1)
    def test_source_unchanged(self):
        original=deepcopy(self.rows); transfer(self.rows,self.blobs,self.db); self.assertEqual(self.rows,original)
    def test_rerun(self):
        self.assertGreater(transfer(self.rows,self.blobs,self.db),0); self.assertEqual(transfer(self.rows,self.blobs,self.db),0)

if __name__ == '__main__': unittest.main()

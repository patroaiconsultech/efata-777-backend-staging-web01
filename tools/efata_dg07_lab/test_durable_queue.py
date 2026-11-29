import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from durable_queue import Queue

class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'queue.sqlite'; self.now=100
        self.q=Queue(self.path,lambda:self.now)
        self.q.submit('a','task',10)
    def test_restart_checkpoint(self):
        l=self.q.claim('a',5); self.q.complete_step(l,1,3); self.now+=6
        q=Queue(self.path,lambda:self.now); l2=q.claim('a')
        self.assertEqual(l2.checkpoint,1); self.assertGreater(l2.fence,l.fence)
        self.assertEqual(q.complete_step(l2,2,4,True),'committed')
        self.assertEqual(q.state('a','task')['spent'],7)
    def test_stale_fenced(self):
        l=self.q.claim('a',1); self.now+=1; l2=self.q.claim('a')
        with self.assertRaisesRegex(ValueError,'STALE'): self.q.complete_step(l,1,2)
        self.q.complete_step(l2,1,2)
    def test_replay_no_charge(self):
        l=self.q.claim('a'); self.q.complete_step(l,1,3,True)
        self.assertEqual(self.q.complete_step(l,1,3,True),'already_committed')
        self.assertEqual(self.q.state('a','task')['spent'],3)
        with self.assertRaisesRegex(ValueError,'CONFLICT'): self.q.complete_step(l,1,4,True)
    def test_budget_block(self):
        l=self.q.claim('a'); self.assertEqual(self.q.complete_step(l,1,11),'budget_blocked')
        self.assertEqual(self.q.state('a','task')['spent'],0); self.assertIsNone(self.q.claim('a'))
    def test_concurrent_claim(self):
        with ThreadPoolExecutor(max_workers=8) as e: results=list(e.map(lambda _:self.q.claim('a'),range(8)))
        self.assertEqual(sum(x is not None for x in results),1)
    def test_retry_bound(self):
        for i in range(3):
            l=self.q.claim('a'); result=self.q.fail(l); self.assertIsNone(self.q.claim('a')); self.now+=60
        self.assertEqual(result,'failed'); self.assertIsNone(self.q.claim('a'))
    def test_cancel(self):
        l=self.q.claim('a'); self.q.cancel('a','task')
        with self.assertRaisesRegex(ValueError,'STALE'): self.q.complete_step(l,1,1)
        self.assertEqual(self.q.state('a','task')['state'],'cancelled')
    def test_tenant_scope(self):
        self.assertIsNone(self.q.claim('b')); self.q.submit('b','task',4)
        self.q.complete_step(self.q.claim('b'),1,4,True)
        self.assertEqual(self.q.state('a','task')['spent'],0)
    def test_transaction_rollback(self):
        l=self.q.claim('a')
        with self.assertRaises(RuntimeError):
            with self.q.tx() as db:
                db.execute('UPDATE tasks SET spent=99'); raise RuntimeError('fault')
        self.assertEqual(self.q.state('a','task')['spent'],0)
        self.q.complete_step(l,1,3)
    def test_duplicate_submit(self):
        self.q.submit('a','task',10)
        with self.assertRaisesRegex(ValueError,'CONFLICT'): self.q.submit('a','task',11)
    def test_expired_attempt_limit(self):
        for _ in range(3): self.q.claim('a',1); self.now+=1
        self.assertIsNone(self.q.claim('a')); self.assertEqual(self.q.state('a','task')['state'],'failed')

if __name__=='__main__': unittest.main()

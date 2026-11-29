"""EFATA-DG03. Synthetic identities, real R01 queue and policy."""
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from durable_queue import Queue
from orkio_v2.services.capability_policy import CapabilityPolicyError
from factory import ACCEPTANCE, CAPABILITY, build, digest, evaluate, generate


class FactoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = 100
        self.q = Queue(Path(self.tmp.name)/"queue.sqlite", lambda: self.clock)
        self.q.submit("lab","task-001",1)
        self.lease = self.q.claim("lab",5)
        self.base = os.environ["DG03_BASE"]

    def run_build(self, mapping=None, **overrides):
        mapping = ACCEPTANCE if mapping is None else mapping
        auth = (CAPABILITY,self.base,"lab","task-001",digest(generate(mapping)),self.lease.fence)
        args = dict(base=self.base,tenant="lab",task="task-001",approval=auth,
                    queue=self.q,lease=self.lease,mapping=mapping)
        return build(os.environ["DG03_BUNDLE"], **(args | overrides))

    def test_write_diff_receipt(self):
        receipt, diff = self.run_build()
        self.assertEqual(receipt["status"],"PASS")
        self.assertEqual(receipt["patch_sha256"],digest(diff))
        self.assertEqual(self.q.state("lab","task-001")["spent"],1)
        out = Path(os.environ["DG03_OUTPUT"])
        (out/"example.patch").write_bytes(diff)
        (out/"receipt.json").write_text(json.dumps(receipt,indent=2)+"\n")

    def test_no_approval(self):
        with self.assertRaises(PermissionError):
            self.run_build(approval=None)

    def test_other_tenant(self):
        with self.assertRaises(PermissionError):
            self.run_build(tenant="another")

    def test_expiry(self):
        self.clock += 6
        with self.assertRaisesRegex(ValueError,"STALE"):
            self.run_build()
        self.assertEqual(self.q.state("lab","task-001")["spent"],0)

    def test_cancel(self):
        self.q.cancel("lab","task-001")
        with self.assertRaisesRegex(ValueError,"STALE"):
            self.run_build()

    def test_semantic_failure(self):
        receipt, diff = self.run_build(ACCEPTANCE | {"todo":"done"})
        self.assertEqual(receipt["status"],"FAIL")
        self.assertIsNone(diff)
        self.assertEqual(receipt["tests"][0],dict(given="todo",expected="doing",actual="done"))
        (Path(os.environ["DG03_OUTPUT"])/"expected_failure.json").write_text(json.dumps(receipt,indent=2)+"\n")

    def test_policy_invalid(self):
        with patch.dict(os.environ, PLATFORM_PYTHON_TOOL_TIMEOUT_SECONDS="nan"):
            with self.assertRaises(CapabilityPolicyError):
                self.run_build()

    def test_invalid_state(self):
        with self.assertRaises(ValueError):
            self.run_build(ACCEPTANCE | {"todo":"other"})

    def test_sql_rejects_table_creation(self):
        with self.assertRaises(sqlite3.DatabaseError):
            evaluate(b"CREATE TABLE unrelated(x)")

    def test_replay_without_second_charge(self):
        self.run_build()
        with self.assertRaises(PermissionError):
            self.run_build()
        self.assertEqual(self.q.state("lab","task-001")["spent"],1)

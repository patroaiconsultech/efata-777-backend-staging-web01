import sqlite3
import unittest
from contextlib import closing

import test_dg02_dispatch_r07 as prior
from mission_recovery_r07 import MissionRecoveryLab
from orkio_v2.runtime.mission_schema_lab import DDL, require_schema

DG02 = 'bf6efad24776e0265a496115e8fecef60d919d9e54d750cca29c3cadda2d759e'
DG09_LAB = '5d6e188bee19d1daf26f705a767fe195de24bcd230b54505087b4231da8abcbc'


class SchemaTests(unittest.TestCase):
    def test_producer_and_dg09_catalog(self):
        with closing(sqlite3.connect(':memory:')) as db:
            for statement in DDL:
                db.execute(statement)
            require_schema(db, DG02)
        with MissionRecoveryLab(gateway=None, authority=None) as lab:
            with closing(sqlite3.connect(lab.blue)) as db:
                require_schema(db, DG09_LAB)
                db.execute('CREATE TABLE extra(k)')
                with self.assertRaises(ValueError):
                    require_schema(db, DG09_LAB)

    def test_altered_definition_or_unexpected_view(self):
        for statement in ('ALTER TABLE dispatch_receipt ADD COLUMN other TEXT',
                          'CREATE VIEW unexpected AS SELECT 1'):
            with self.subTest(statement=statement), closing(sqlite3.connect(':memory:')) as db:
                for sql in DDL:
                    db.execute(sql)
                db.execute(statement)
                with self.assertRaises(ValueError):
                    require_schema(db, DG02)

    def test_historical_receipt_is_not_permission(self):
        fixture = prior.DispatchProof('test_restart_then_authorized_replays')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        read = lambda: dict(fixture.store.dispatch_history(fixture.request, fixture.mid))
        task_id = fixture.item.task.task_id
        self.assertIsNone(read()[task_id])
        with self.assertRaises(PermissionError):
            fixture.prepare()
        fixture.auth.grants[task_id] = fixture.valid
        self.assertEqual(fixture.prepare(), fixture.prepare())
        fixture.auth.grants.clear()
        self.assertEqual(read()[task_id], fixture.valid.approval_id)
        with self.assertRaises(PermissionError):
            fixture.prepare()
        with self.assertRaises(PermissionError):
            fixture.store.dispatch_history(object(), fixture.mid)

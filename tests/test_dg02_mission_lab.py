"""EFATA-DG02 synthetic specialists and server-owned approvals."""
import unittest
from dataclasses import replace

from orkio_v2.runtime.contracts import CanonicalTurnContext, RuntimeChannel, RuntimeRouteFamily
from orkio_v2.runtime.mission_lab import Approval, Mission, Task, delegate


class Delegation(unittest.TestCase):
    def setUp(self):
        self.turn = CanonicalTurnContext("exec","req","thread","tenant","user","team","chair",
            "chair","chair","Chair",None,RuntimeRouteFamily.TEAM,RuntimeChannel.CHAT_JSON,
            True,"lab",False,False,True)
        self.m = Mission("mission","tenant","user","thread","chair","exec","req")
        self.calls = []

    def team(self, n):
        tasks = tuple(Task(f"task{i}", f"agent{i}", "count") for i in range(n))
        def handler(i):
            def count():
                self.calls.append(i)
                return str(sum(range(i+2))), f"fixture:{i}"
            return count
        return tasks, tuple(Approval(self.m,t,f"grant-{t.task_id}") for t in tasks), {
            (t.agent_id,t.capability):handler(i) for i,t in enumerate(tasks)}

    def test_teams(self):
        for n in range(2,9):
            with self.subTest(n=n):
                self.calls.clear()
                result = delegate(self.turn,self.m,*self.team(n))
                self.assertEqual(self.calls,list(range(n)))
                self.assertEqual(len(result.run.consults),n)
                self.assertEqual(result.mission,self.m)
                for i,row in enumerate(result.contributions):
                    self.assertEqual(row.message,result.run.contributions[i])
                    self.assertEqual(row.message.source_agent_id,f"agent{i}")
                    self.assertEqual(row.message.target_turn_owner_agent_id,"chair")
                    self.assertEqual(row.authorization_ref,f"grant-task{i}")
                    self.assertIn(f"agent{i}: {sum(range(i+2))} [fixture:{i}]",result.synthesis)

    def test_scope(self):
        for field in ("user_id","owner_agent_id","tenant_id","thread_id","execution_id","correlation_id"):
            with self.subTest(field=field), self.assertRaises(PermissionError):
                delegate(self.turn,replace(self.m,**{field:"other"}),*self.team(2))
        self.assertEqual(self.calls,[])

    def test_grants(self):
        tasks,grants,registry = self.team(2)
        for invalid in (grants[:1], (grants[0],replace(grants[1],mission=replace(self.m,tenant_id="other"))),
                        (grants[0],replace(grants[1],task=replace(tasks[1],capability="write")))):
            with self.assertRaises(PermissionError):
                delegate(self.turn,self.m,tasks,invalid,registry)
        self.assertEqual(self.calls,[])

    def test_registry(self):
        tasks,grants,registry=self.team(2)
        registry.pop(("agent1","count"))
        with self.assertRaises(PermissionError):
            delegate(self.turn,self.m,tasks,grants,registry)
        self.assertEqual(self.calls,[])

    def test_turn_denied(self):
        for field in ("ownership_locked","execution_allowed"):
            with self.assertRaises(PermissionError):
                delegate(replace(self.turn,**{field:False}),self.m,*self.team(2))
        self.assertEqual(self.calls,[])

    def test_duplicates(self):
        tasks,grants,registry=self.team(2)
        with self.assertRaises(ValueError):
            delegate(self.turn,self.m,(tasks[0],tasks[0]),grants,registry)
        self.assertEqual(self.calls,[])

    def test_missing_evidence(self):
        tasks,grants,registry=self.team(2)
        registry[("agent0","count")] = lambda: ("ok","")
        with self.assertRaises(ValueError):
            delegate(self.turn,self.m,tasks,grants,registry)

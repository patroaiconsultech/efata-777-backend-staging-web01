"""Run with backend/src and backend/tools on PYTHONPATH. All identities synthetic."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from efata_dg03_lab import factory
from efata_dg07_lab.durable_queue import Queue
from orkio_v2.runtime.contracts import CanonicalTurnContext, RuntimeChannel, RuntimeRouteFamily
from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore, review_approval
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_intent_draft import SessionBinding
from orkio_v2.services.jarvis_journey_lab import ProposalConfirmation
from orkio_v2.services.jarvis_mission_bridge_lab import ProposalConsent
from orkio_v2.services.jarvis_mission_proposal import AuthorizedTurn, ProposalRejected


class Fixtures:
    def __init__(self):
        self.request = object()
        self.binding = SessionBinding('tenant', 'actor', 'thread', 'session')
        self.context = CanonicalTurnContext('exec', 'corr', 'thread', 'tenant', 'actor',
            'chair', 'chair', 'chair', 'chair', 'Chair', None, RuntimeRouteFamily.DIRECT_AGENT,
            RuntimeChannel.REALTIME, True, 'lab', True, False, False)
        self.plan = (Assignment('factory', factory.CAPABILITY), Assignment('worker', 'queue.preview'))
        self.expiry = datetime.now(timezone.utc) + timedelta(minutes=3)
        self.active = True

    def authenticated_binding(self, request):
        return self.binding if request is self.request else None

    def resolve(self, actor, turn_id):
        return AuthorizedTurn(actor, turn_id, 'Gerar aplicação de tarefas', 'voice',
                              True, self.active, True, 'policy')

    def canonical_context(self, actor, turn_id):
        return self.context

    def proposal_consent(self, intent, ctx):
        return ProposalConsent(self.binding, intent.intent_id, intent.content_digest, ctx.request_id,
            ctx.execution_id, ctx.turn_owner_agent_id, 'consent', self.expiry, 'authenticated_ui')

    def confirmation(self, journey_id, c):
        i, m = c.intent, c.mission
        return ProposalConfirmation(i.binding, journey_id, m.mission_id, i.intent_id,
            i.content_digest, m.correlation_id, m.execution_id, m.owner_agent_id,
            c.consent_evidence_id, 'confirmation', self.expiry)

    def turn(self, request, journey_id):
        return self.context if request is self.request else None

    def team(self, mission):
        return self.plan


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'mission.db'
        self.a = Fixtures()
        self.g = JarvisGatewayLab(sessions=self.a, authority=self.a)
        self.store = self.reopen()
        self.jid = self.g.start(request=self.a.request, turn_id='turn')['journey_id']

    def reopen(self):
        return MissionStore(self.path, gateway=self.g, authority=self.a)

    def confirm(self):
        self.g.confirm(request=self.a.request, journey_id=self.jid)

    def admit(self):
        return self.store.admit(self.a.request, self.jid)

    def test_jarvis_confirmation_required(self):
        with self.assertRaises(PermissionError):
            self.admit()

    def test_spoof_and_revocation(self):
        self.confirm()
        self.admit()
        with self.assertRaises(ProposalRejected):
            self.store.pending({'actor': 'actor', 'approval': True}, self.jid)
        self.a.active = False
        with self.assertRaises((PermissionError, ProposalRejected)):
            self.store.pending(self.a.request, self.jid)

    def test_scope_and_persistence_authority(self):
        self.confirm()
        context = self.a.context
        for field in ('tenant_id', 'thread_id', 'user_id', 'request_id', 'execution_id',
                      'turn_owner_agent_id', 'ownership_locked', 'internal_persistence_allowed'):
            mutation = False if field.endswith(('locked','allowed')) else 'other'
            self.a.turn = lambda *_: replace(context, **{field: mutation})
            with self.subTest(field=field), self.assertRaises(PermissionError):
                self.admit()

    def test_race_and_restart(self):
        self.confirm()
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.admit(), range(8)))
        expected = self.reopen().pending(self.a.request, self.jid)
        self.assertEqual(len(expected), 2)
        self.assertTrue(all(r == expected for r in results))

    def test_conflicting_plan_and_rollback(self):
        self.confirm()
        original = self.a.plan
        self.a.plan = original[:1]
        with self.assertRaises(ValueError):
            self.admit()
        self.a.plan = original
        saved = self.admit()
        self.a.plan = tuple(reversed(original))
        with self.assertRaises(ValueError):
            self.admit()
        self.assertEqual(self.reopen().pending(self.a.request, self.jid), saved)

    def test_cancel_and_replay(self):
        self.confirm()
        self.admit()
        self.store.cancel(self.a.request, self.jid)
        self.reopen().cancel(self.a.request, self.jid)
        self.assertEqual(self.reopen().pending(self.a.request, self.jid), ())
        with self.assertRaises(PermissionError):
            self.admit()

    def test_downstream_synthetic_consumer_contracts(self):
        self.confirm()
        build, queue_item = self.admit()
        self.assertEqual(build.task.capability, factory.CAPABILITY)
        self.assertEqual(build.state, 'awaiting_approval')
        self.assertNotEqual(build.payload_sha256, queue_item.payload_sha256)
        # Read-only factory preview. The builder and worker loop are never invoked.
        preview = factory.evaluate(factory.generate(factory.ACCEPTANCE))
        self.assertTrue(all(r['actual'] == r['expected'] for r in preview))
        # Disposable DG07 fixture: transport tenant/task to a real queue row, no claim.
        queue = Queue(self.path.with_name('queue.db'))
        queue.submit(queue_item.mission.tenant_id, queue_item.task.task_id, budget=0)
        row = queue.state(queue_item.mission.tenant_id, queue_item.task.task_id)
        self.assertEqual((row['task'], row['state']), (queue_item.task.task_id, 'queued'))


    def test_unrelated_approval_cannot_authorize_factory(self):
        self.confirm()
        item = self.admit()[0]
        m, t = item.mission, item.task
        binding = SimpleNamespace(tenant_id=m.tenant_id, user_id=m.user_id, thread_id=m.thread_id,
            execution_id=m.execution_id, correlation_id=m.correlation_id, mission_id=m.mission_id,
            task_id=t.task_id, agent_id=t.agent_id)
        intent = SimpleNamespace(kind='execution', payload_sha256=item.payload_sha256, binding=binding)
        with self.assertRaises(PermissionError):
            review_approval(item, intent=intent, ledger=None)

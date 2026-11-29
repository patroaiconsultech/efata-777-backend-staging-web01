"""DG04 R08: read/admit an actual DG02 mission, never dispatch it.

Trusted composition only. No direct database writes or approval minting. The
receipt is a correlation digest of a read-back, not a signature or worker receipt.
"""
from hashlib import sha256
import json
from uuid import UUID
import re

from ..runtime.mission_store_lab import MissionStore, WorkItem
from .jarvis_mission_proposal import ProposalRejected


class MissionStateUnknown(RuntimeError):
    """The caller must reconcile, not assume a timed-out write was rolled back."""


class MissionStatusLab:
    def __init__(self, *, store: MissionStore, handoff):
        if not isinstance(store, MissionStore) or store.gateway is not handoff.gateway:
            raise PermissionError('JARVIS_STORE_BINDING_DENIED')
        self.store, self.handoff = store, handoff
        # Access only under the HTTP adapter's shared lock. An attempted write
        # may have committed before a timeout. Never advertise cancellation then
        # without a successful DG02 cancellation. No distributed fencing here.
        self.attempted: set[str] = set()

    @staticmethod
    def _receipt(offer, items):
        mission = offer.candidate.mission
        if (not isinstance(items, tuple) or not 2 <= len(items) <= 8
                or any(type(i) is not WorkItem or i.mission != mission
                       or i.state != 'awaiting_approval' for i in items)):
            raise ProposalRejected('JARVIS_MISSION_READBACK_DENIED')
        ids = [i.task.task_id for i in items]
        try:
            if len(set(ids)) != len(ids) or any(str(UUID(x)) != x for x in ids):
                raise ValueError('task IDs')
            if any(not isinstance(i.payload_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', i.payload_sha256) for i in items):
                raise ValueError('payload digest')
        except (ValueError, TypeError, AttributeError):
            raise ProposalRejected('JARVIS_MISSION_READBACK_DENIED') from None
        schema = 'dg04.jarvis-mission-readback.lab.v1'
        evidence = [schema, offer.receipt_id, mission.mission_id,
                    [[i.task.task_id, i.payload_sha256] for i in items]]
        digest = sha256(json.dumps(evidence, separators=(',', ':')).encode()).hexdigest()
        return {'schema_version': schema, 'journey_id': offer.journey_id,
                'revision': offer.revision, 'candidate_id': mission.mission_id,
                'intent_id': offer.candidate.intent.intent_id,
                'request_id': mission.correlation_id, 'mission_id': mission.mission_id,
                'receipt_id': digest, 'status': 'mission_persisted',
                'task_count': len(items), 'assignment_state': 'awaiting_approval',
                'worker_state': 'not_observed', 'durable': True,
                'execution_allowed': False, 'human_approval_required': True}

    def read(self, *, request, journey_id):
        before = self.handoff.offer(request=request, journey_id=journey_id)
        items = self.store.pending(request, journey_id)
        after = self.handoff.offer(request=request, journey_id=journey_id)
        if before != after:
            raise ProposalRejected('JARVIS_MISSION_READBACK_DENIED')
        return self._receipt(after, items)

    def admit(self, *, request, journey_id):
        before = self.handoff.offer(request=request, journey_id=journey_id)
        prior = journey_id in self.attempted
        self.attempted.add(journey_id)
        try:
            items = self.store.admit(request, journey_id)
        except (PermissionError, ValueError):
            # DG02's transaction rolls back these explicit denials. Preserve
            # any earlier uncertain/successful attempt, but not a first denial.
            if not prior:
                self.attempted.discard(journey_id)
            raise
        observed = self.read(request=request, journey_id=journey_id)
        if observed != self._receipt(before, items):
            raise MissionStateUnknown('JARVIS_MISSION_STATE_UNKNOWN')
        return observed

    def end(self, *, request, journey_id, action):
        gateway = self.handoff.gateway
        snapshot = gateway.observe(request=request, journey_id=journey_id)
        if snapshot['phase'] in ('cancelled', 'disconnected'):
            return snapshot
        if snapshot['phase'] == 'execution_pending':
            try:
                # Read existing assignment, never create one while cancelling.
                self.store.pending(request, journey_id)
            except PermissionError:
                if journey_id in self.attempted:
                    raise MissionStateUnknown('JARVIS_MISSION_STATE_UNKNOWN') from None
                # No known attempted write in this composition. Only the local
                # journey is ended; its snapshot never asserts DB cancellation.
            else:
                self.store.cancel(request, journey_id)
        elif journey_id in self.attempted:
            # Revocation/expiry can make DG02 cancellation inaccessible. Do
            # not replace that ambiguity with a success claim.
            raise MissionStateUnknown('JARVIS_MISSION_STATE_UNKNOWN')
        return getattr(gateway, action)(request=request, journey_id=journey_id)

"""EFATA-DG04 R05: bounded, in-process, server-adapter-only proposal gateway.

Not an HTTP route or authentication provider. The injected resolver must obtain
identity from authenticated server middleware, never from client payloads.
No queue, persistent mission, approval grant, provider or document access.
"""
from dataclasses import dataclass
from threading import Lock
from typing import Protocol
from uuid import UUID

from .jarvis_intent_draft import SessionBinding, _identifier
from .jarvis_journey_lab import JarvisJourney, JourneyAuthority
from .jarvis_mission_bridge_lab import MissionCandidate
from .jarvis_mission_proposal import ProposalRejected


class SessionAuthority(Protocol):
    def authenticated_binding(self, request: object) -> SessionBinding | None:
        """Resolve the request in trusted middleware; check current active membership."""
        ...


@dataclass(frozen=True, slots=True)
class _Entry:
    actor: SessionBinding
    turn_id: str
    journey: JarvisJourney


class JarvisGatewayLab:
    """Bounded registry; duplicate turn is not a new journey, even after cancellation.

    Full registries reject new turns. Restart loses the registry; distributed
    replay prevention and atomic revocation remain unproved. No write privileges.
    """
    def __init__(self, *, sessions: SessionAuthority, authority: JourneyAuthority,
                 capacity: int = 128):
        if type(capacity) is not int or not 1 <= capacity <= 1024:
            raise ValueError('JARVIS_INVALID_CAPACITY')
        self._sessions, self._authority, self._capacity = sessions, authority, capacity
        self._lock = Lock()
        self._by_turn: dict[tuple[SessionBinding, str], str] = {}
        self._entries: dict[str, _Entry] = {}

    def _actor(self, request: object) -> SessionBinding:
        try:
            actor = self._sessions.authenticated_binding(request)
            if not isinstance(actor, SessionBinding):
                raise ValueError('invalid identity')
            for value in (actor.tenant_id, actor.user_id, actor.thread_id, actor.session_id):
                _identifier(value)
            return actor
        except Exception:
            raise ProposalRejected('JARVIS_SESSION_DENIED') from None

    def _entry(self, actor: SessionBinding, journey_id: str) -> _Entry:
        try:
            if type(journey_id) is not str or str(UUID(journey_id)) != journey_id:
                raise ValueError('invalid ID')
            with self._lock:
                entry = self._entries.get(journey_id)
            if entry is None or entry.actor != actor:
                raise ValueError('not owned')
            return entry
        except (ValueError, TypeError, AttributeError):
            # Same error for absent and foreign IDs; do not expose existence.
            raise ProposalRejected('JARVIS_JOURNEY_DENIED') from None

    def start(self, *, request: object, turn_id: str) -> dict[str, object]:
        actor = self._actor(request)
        try:
            _identifier(turn_id)
        except ValueError:
            raise ProposalRejected('JARVIS_TURN_DENIED') from None
        key = actor, turn_id
        with self._lock:
            existing = self._by_turn.get(key)
            if existing is None:
                if len(self._entries) >= self._capacity:
                    raise ProposalRejected('JARVIS_REGISTRY_FULL')
                journey = JarvisJourney(actor=actor, turn_id=turn_id, authority=self._authority)
                # Propose under registry lock to publish a single journey for this turn.
                snapshot = journey.propose(actor=actor)
                if self._actor(request) != actor:
                    raise ProposalRejected('JARVIS_SESSION_DENIED')
                journey_id = snapshot['journey_id']
                self._entries[journey_id] = _Entry(actor, turn_id, journey)
                self._by_turn[key] = journey_id
                return snapshot
            entry = self._entries[existing]
        return self._snapshot(request, actor, entry, 'observe')

    def _snapshot(self, request, actor, entry, action):
        snapshot = getattr(entry.journey, action)(actor=actor)
        if self._actor(request) != actor:
            # No receipt is delivered; do not claim remote cancellation/revocation.
            raise ProposalRejected('JARVIS_SESSION_DENIED')
        return snapshot

    def _action(self, request, journey_id, action):
        actor = self._actor(request)
        return self._snapshot(request, actor, self._entry(actor, journey_id), action)

    def confirm(self, *, request: object, journey_id: str):
        return self._action(request, journey_id, 'confirm')

    def observe(self, *, request: object, journey_id: str):
        return self._action(request, journey_id, 'observe')

    def cancel(self, *, request: object, journey_id: str):
        return self._action(request, journey_id, 'cancel')

    def disconnect(self, *, request: object, journey_id: str):
        return self._action(request, journey_id, 'disconnect')

    def confirmed_candidate(self, *, request: object, journey_id: str) -> MissionCandidate | None:
        """Internal consumer port only. The result cannot authorize DG02 delegation."""
        actor = self._actor(request)
        candidate = self._entry(actor, journey_id).journey.confirmed_candidate(actor=actor)
        if self._actor(request) != actor:
            raise ProposalRejected('JARVIS_SESSION_DENIED')
        return candidate

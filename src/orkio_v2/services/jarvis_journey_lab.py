"""DG04 R04: in-memory, single-journey coordinator; no live routes or execution.

Only trusted server adapters may construct this object or supply its ports.
Confirmation is separate from proposal consent and never grants execution.
"""
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from threading import Lock
from typing import Protocol
from uuid import uuid4

from .jarvis_intent_draft import SessionBinding, _identifier
from .jarvis_mission_bridge_lab import LabAuthority, MissionCandidate, prepare_lab_mission
from .jarvis_mission_proposal import ProposalRejected


@dataclass(frozen=True, slots=True)
class ProposalConfirmation:
    binding: SessionBinding
    journey_id: str
    candidate_id: str
    intent_id: str
    content_digest: str
    request_id: str
    execution_id: str
    owner_agent_id: str
    consent_evidence_id: str
    evidence_id: str
    expires_at: datetime
    channel: str = 'authenticated_ui'
    purpose: str = 'confirm_lab_proposal'


class JourneyAuthority(LabAuthority, Protocol):
    def confirmation(self, journey_id: str, candidate: MissionCandidate) -> ProposalConfirmation | None:
        """Read independently authenticated human confirmation; never parse speech/client flags."""
        ...


class JarvisJourney:
    """One bounded, process-local journey. No persistence, queue, dispatch or document reads.

    Lock serializes local transitions only; IAM+storage atomicity remains DG06/DG07.
    Disconnect is terminal; reauthentication and a fresh journey are mandatory.
    """
    def __init__(self, *, actor: SessionBinding, turn_id: str, authority: JourneyAuthority):
        if not isinstance(actor, SessionBinding):
            raise ProposalRejected('JARVIS_INVALID_ACTOR')
        for v in (actor.tenant_id, actor.user_id, actor.thread_id, actor.session_id, turn_id):
            _identifier(v)
        self._actor, self._turn_id, self._authority = actor, turn_id, authority
        self._id = str(uuid4())
        self._expires = datetime.now(timezone.utc) + timedelta(minutes=5)
        self._lock = Lock()
        self._phase, self._revision = 'idle', 0
        self._candidate = None
        self._confirmed = None

    def _scope(self, actor):
        if not isinstance(actor, SessionBinding) or actor != self._actor:
            raise ProposalRejected('JARVIS_JOURNEY_SCOPE_DENIED')

    def _transition(self, phase):
        if self._phase != phase:
            self._revision += 1
            self._phase = phase
        if phase in ('cancelled', 'revoked', 'disconnected', 'expired', 'rejected'):
            self._candidate = self._confirmed = None

    def _terminal(self):
        return self._phase in ('cancelled', 'revoked', 'disconnected', 'expired', 'rejected')

    def _fresh(self):
        if datetime.now(timezone.utc) >= self._expires:
            self._transition('expired')
            return False
        return True

    def _read_candidate(self):
        return prepare_lab_mission(actor=self._actor, turn_id=self._turn_id, authority=self._authority)

    def _read_confirmation(self, candidate):
        r = self._authority.confirmation(self._id, candidate)
        if r is None:
            return None
        i, m = candidate.intent, candidate.mission
        if (not isinstance(r, ProposalConfirmation) or r.binding != self._actor
                or (r.journey_id, r.candidate_id, r.intent_id, r.content_digest, r.request_id,
                    r.execution_id, r.owner_agent_id, r.consent_evidence_id) !=
                   (self._id, m.mission_id, i.intent_id, i.content_digest, m.correlation_id,
                    m.execution_id, m.owner_agent_id, candidate.consent_evidence_id)
                or r.channel != 'authenticated_ui' or r.purpose != 'confirm_lab_proposal'
                or r.evidence_id == candidate.consent_evidence_id
                or not isinstance(r.expires_at, datetime) or r.expires_at.utcoffset() is None
                or r.expires_at <= datetime.now(timezone.utc)):
            raise ProposalRejected('JARVIS_CONFIRMATION_DENIED')
        _identifier(r.evidence_id)
        return r

    def _snapshot(self):
        c = self._candidate
        return {'schema_version': 'dg04.jarvis-journey.lab.v1', 'journey_id': self._id,
                'revision': self._revision, 'phase': self._phase,
                'candidate_id': c.mission.mission_id if c else None,
                'intent_id': c.intent.intent_id if c else None,
                'request_id': c.mission.correlation_id if c else None,
                'source': c.intent.source if c else None,
                'mission_id': None, 'execution_allowed': False, 'human_approval_required': True,
                'security_gate': 'SEC-P0-001_GLOBAL_NOT_PROVEN'}

    def propose(self, *, actor: SessionBinding):
        with self._lock:
            self._scope(actor)
            if self._terminal():
                return self._snapshot()
            if not self._fresh():
                return self._snapshot()
            if self._phase == 'idle':
                try:
                    self._candidate = self._read_candidate()
                    self._transition('proposal_only')
                except Exception:
                    self._transition('rejected')
            else:
                self._revalidate()
            return self._snapshot()

    def _revalidate(self):
        if self._terminal() or not self._fresh() or self._candidate is None:
            return False
        try:
            current = self._read_candidate()
            if current != self._candidate:
                raise ProposalRejected('JARVIS_CANDIDATE_CHANGED')
            if self._confirmed is not None and self._read_confirmation(current) != self._confirmed:
                raise ProposalRejected('JARVIS_CONFIRMATION_CHANGED')
        except Exception:
            self._transition('revoked')
            return False
        return True

    def confirm(self, *, actor: SessionBinding):
        """No client consent flag; confirmation fetched from a separate authority port."""
        with self._lock:
            self._scope(actor)
            if not self._revalidate() or self._phase != 'proposal_only':
                return self._snapshot()
            try:
                receipt = self._read_confirmation(self._candidate)
                if receipt is None:
                    return self._snapshot()
                if not self._revalidate():
                    return self._snapshot()
                if self._read_confirmation(self._candidate) != receipt or not self._fresh():
                    raise ProposalRejected('JARVIS_CONFIRMATION_CHANGED')
                self._confirmed = receipt
                self._transition('execution_pending')
            except Exception:
                if not self._terminal():
                    self._transition('revoked')
            return self._snapshot()

    def observe(self, *, actor: SessionBinding):
        with self._lock:
            self._scope(actor)
            self._revalidate()
            return self._snapshot()

    def cancel(self, *, actor: SessionBinding):
        with self._lock:
            self._scope(actor)
            if not self._terminal():
                self._transition('cancelled')
            return self._snapshot()

    def disconnect(self, *, actor: SessionBinding):
        with self._lock:
            self._scope(actor)
            if not self._terminal():
                self._transition('disconnected')
            return self._snapshot()

    def confirmed_candidate(self, *, actor: SessionBinding) -> MissionCandidate | None:
        """Internal DG02 handoff of a *non-executable* candidate, never a durable receipt."""
        with self._lock:
            self._scope(actor)
            if not self._revalidate() or self._phase != 'execution_pending':
                return None
            return self._candidate

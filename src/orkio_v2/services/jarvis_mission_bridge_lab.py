"""EFATA-DG04 R03: offline C02 -> DG02 adapter, never wired to live routes.

No store, network, document access, task delegation, approval grant or execution.
The authority ports are server-side only and have no production implementation.
"""
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Protocol
from uuid import NAMESPACE_URL, uuid5

from ..runtime.contracts import CanonicalTurnContext, RuntimeChannel
from ..runtime.mission_lab import Mission
from ..runtime.realtime import realtime_identity_from_turn
from .jarvis_intent_draft import SessionBinding, _identifier
from .jarvis_mission_proposal import TurnAuthority, VoiceCommandIntent, prepare_proposal, ProposalRejected


@dataclass(frozen=True, slots=True)
class ProposalConsent:
    """Separate server-owned receipt for LAB proposal only, never execution approval."""
    binding: SessionBinding
    intent_id: str
    content_digest: str
    request_id: str
    execution_id: str
    owner_agent_id: str
    evidence_id: str
    expires_at: datetime
    channel: str
    purpose: str = 'lab_mission_proposal'


class LabAuthority(TurnAuthority, Protocol):
    def canonical_context(self, actor: SessionBinding, turn_id: str) -> CanonicalTurnContext | None: ...
    def proposal_consent(self, intent: VoiceCommandIntent, context: CanonicalTurnContext) -> ProposalConsent | None: ...


@dataclass(frozen=True, slots=True)
class MissionCandidate:
    intent: VoiceCommandIntent = field(repr=False)
    mission: Mission
    blocked_context: CanonicalTurnContext = field(repr=False)
    consent_evidence_id: str

    def preview(self) -> dict[str, object]:
        # Candidate ID is NOT a durable mission ID. Do not include transcript or identity.
        return {'schema_version': 'dg04.jarvis-lab-preview.v1', 'status': 'proposal_only',
                'intent_id': self.intent.intent_id, 'correlation_id': self.intent.correlation_id,
                'runtime_request_id': self.mission.correlation_id,
                'candidate_id': self.mission.mission_id, 'mission_id': None,
                'source': self.intent.source, 'execution_allowed': False,
                'human_approval_required': True, 'security_gate': 'SEC-P0-001_BLOCKED'}


def _check_context(context, actor, source):
    if not isinstance(context, CanonicalTurnContext):
        raise ProposalRejected('JARVIS_CONTEXT_INVALID')
    if (context.tenant_id, context.user_id, context.thread_id) != (actor.tenant_id, actor.user_id, actor.thread_id):
        raise ProposalRejected('JARVIS_CONTEXT_SCOPE_MISMATCH')
    if context.ownership_locked is not True or context.governance_mode != 'lab':
        raise ProposalRejected('JARVIS_LAB_ONLY')
    for v in (context.request_id, context.execution_id, context.turn_owner_agent_id):
        _identifier(v)
    if source == 'voice':
        realtime_identity_from_turn(context)
    elif context.channel not in (RuntimeChannel.CHAT_JSON, RuntimeChannel.CHAT_SSE):
        raise ProposalRejected('JARVIS_CHANNEL_MISMATCH')
    return context


def _check_consent(consent, intent, context, now):
    if not isinstance(consent, ProposalConsent):
        raise ProposalRejected('JARVIS_CONSENT_REQUIRED')
    if (consent.binding != intent.binding or consent.intent_id != intent.intent_id
            or consent.content_digest != intent.content_digest or consent.request_id != context.request_id
            or consent.execution_id != context.execution_id or consent.owner_agent_id != context.turn_owner_agent_id
            or consent.channel != 'authenticated_ui' or consent.purpose != 'lab_mission_proposal'):
        raise ProposalRejected('JARVIS_CONSENT_SCOPE_MISMATCH')
    if (not isinstance(consent.expires_at, datetime) or consent.expires_at.utcoffset() is None
            or consent.expires_at <= now):
        raise ProposalRejected('JARVIS_CONSENT_EXPIRED')
    _identifier(consent.evidence_id)


def prepare_lab_mission(*, actor: SessionBinding, turn_id: str, authority: LabAuthority) -> MissionCandidate:
    """Map to actual DG02 Mission type; no durable admission. Reject on changed reads.

    SEC-P0-001 remains blocked: deliberately only synthetic/offline lab governance.
    Rechecking is not atomic authorization; future transactional adapter required.
    """
    try:
        intent = prepare_proposal(actor=actor, turn_id=turn_id, authority=authority).intent
        ctx = _check_context(authority.canonical_context(actor, turn_id), actor, intent.source)
        consent = authority.proposal_consent(intent, ctx)
        _check_consent(consent, intent, ctx, datetime.now(timezone.utc))
        # Re-resolve final turn, ownership and consent after the independent receipt read.
        current = prepare_proposal(actor=actor, turn_id=turn_id, authority=authority).intent
        latest_ctx = _check_context(authority.canonical_context(actor, turn_id), actor, current.source)
        latest_consent = authority.proposal_consent(current, latest_ctx)
        _check_consent(latest_consent, current, latest_ctx, datetime.now(timezone.utc))
        if current != intent or latest_ctx != ctx or latest_consent != consent:
            raise ProposalRejected('JARVIS_AUTHORITY_CHANGED')
        # C02 correlation is intent-derived; DG02 requires canonical request_id.
        # Preserve both; do not overwrite request_id or manufacture an approval.
        candidate_id = str(uuid5(NAMESPACE_URL, 'efata:dg04:lab:' + intent.intent_id))
        mission = Mission(candidate_id, ctx.tenant_id, ctx.user_id, ctx.thread_id,
                          ctx.turn_owner_agent_id, ctx.execution_id, ctx.request_id)
        blocked = replace(ctx, execution_allowed=False, external_write_allowed=False,
                          internal_persistence_allowed=False)
        return MissionCandidate(intent, mission, blocked, consent.evidence_id)
    except ProposalRejected:
        raise
    except Exception:
        raise ProposalRejected('JARVIS_BRIDGE_DENIED') from None

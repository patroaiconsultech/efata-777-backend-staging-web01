"""DG04 R02: isolated G1 proposal, no route, event publication or write.

Trusted server adapters MUST authenticate actor, recheck ACL and resolve a
final turn in a single authoritative read. These protocols are not runtime
contracts yet; never deserialize their return types from a client request.
"""
from dataclasses import dataclass, field
from typing import Literal, Protocol

from .jarvis_intent_draft import SessionBinding, build_draft, _identifier


class ProposalRejected(ValueError):
    """Fail closed; codes do not expose transcript or identity."""


@dataclass(frozen=True, slots=True)
class AuthorizedTurn:
    binding: SessionBinding
    turn_id: str
    transcript: str = field(repr=False)
    source: Literal['voice', 'text']
    final: bool
    active: bool
    proposal_allowed: bool
    policy_evidence_id: str


class TurnAuthority(Protocol):
    def resolve(self, actor: SessionBinding, turn_id: str) -> AuthorizedTurn | None:
        """Read server-owned final turn, current session and policy; no writes."""
        ...


@dataclass(frozen=True, slots=True)
class VoiceCommandIntent:
    binding: SessionBinding
    turn_id: str
    intent_id: str
    correlation_id: str
    content_digest: str
    source: Literal['voice', 'text']
    transcript: str = field(repr=False)
    policy_evidence_id: str
    schema_version: str = field(default='dg04.voice-intent.proposal.v1', init=False)


@dataclass(frozen=True, slots=True)
class MissionRequestedProposal:
    intent: VoiceCommandIntent = field(repr=False)
    schema_version: str = field(default='dg04.mission-request.proposal.v1', init=False)
    candidate_event: str = field(default='MissionRequested', init=False)
    status: str = field(default='proposal_only', init=False)
    mission_id: None = field(default=None, init=False)
    human_approval_required: bool = field(default=True, init=False)
    execution_allowed: bool = field(default=False, init=False)
    event_published: bool = field(default=False, init=False)


def prepare_proposal(*, actor: SessionBinding, turn_id: str,
                     authority: TurnAuthority) -> MissionRequestedProposal:
    """Only server callers; no transcript, approval or policy from client input."""
    try:
        if not isinstance(actor, SessionBinding):
            raise ValueError('INVALID_ACTOR')
        for value in (actor.tenant_id, actor.user_id, actor.thread_id, actor.session_id, turn_id):
            _identifier(value)
        turn = authority.resolve(actor, turn_id)
    except Exception:
        raise ProposalRejected('JARVIS_AUTHORITY_UNAVAILABLE_OR_INVALID') from None
    if (not isinstance(turn, AuthorizedTurn) or turn.binding != actor
            or turn.turn_id != turn_id or turn.proposal_allowed is not True):
        raise ProposalRejected('JARVIS_PROPOSAL_DENIED')
    try:
        policy = _identifier(turn.policy_evidence_id)
        draft = build_draft(authenticated=actor, session_owner=turn.binding,
                            turn_id=turn_id, transcript=turn.transcript,
                            source=turn.source, final=turn.final,
                            session_active=turn.active)
    except (ValueError, TypeError, UnicodeError):
        raise ProposalRejected('JARVIS_INVALID_OR_INACTIVE_TURN') from None
    return MissionRequestedProposal(VoiceCommandIntent(
        binding=actor, turn_id=turn_id, intent_id=draft.request_key,
        correlation_id=draft.request_key, content_digest=draft.content_digest,
        source=draft.source, transcript=draft.transcript, policy_evidence_id=policy))


@dataclass(frozen=True, slots=True)
class MissionReceipt:
    binding: SessionBinding
    intent_id: str
    correlation_id: str
    content_digest: str
    mission_id: str


class MissionReceiptReader(Protocol):
    def lookup(self, binding: SessionBinding, intent_id: str) -> MissionReceipt | None:
        """DG02/DG07 future adapter: scoped read of durable receipt; no writes."""
        ...


@dataclass(frozen=True, slots=True)
class MissionObservation:
    intent_id: str
    correlation_id: str
    mission_id: str | None
    status: Literal['not_observed', 'receipt_observed']
    execution_allowed: bool = field(default=False, init=False)
    human_approval_verified: bool = field(default=False, init=False)


def observe_mission(*, actor: SessionBinding, turn_id: str,
                    authority: TurnAuthority, reader: MissionReceiptReader) -> MissionObservation:
    """Recheck authorization, then correlate only a trusted server receipt.

    Receipt visibility must also be enforced by the reader. Not an approval,
    mission creation, execution authorization or proof of exactly-once.
    """
    i = prepare_proposal(actor=actor, turn_id=turn_id, authority=authority).intent
    try:
        receipt = reader.lookup(i.binding, i.intent_id)
    except Exception:
        raise ProposalRejected('JARVIS_RECEIPT_UNAVAILABLE') from None
    if receipt is None:
        return MissionObservation(i.intent_id, i.correlation_id, None, 'not_observed')
    if (not isinstance(receipt, MissionReceipt) or receipt.binding != i.binding
            or receipt.intent_id != i.intent_id or receipt.correlation_id != i.correlation_id
            or receipt.content_digest != i.content_digest):
        raise ProposalRejected('JARVIS_RECEIPT_MISMATCH')
    try:
        mission_id = _identifier(receipt.mission_id)
    except ValueError:
        raise ProposalRejected('JARVIS_RECEIPT_INVALID') from None
    return MissionObservation(i.intent_id, i.correlation_id, mission_id, 'receipt_observed')

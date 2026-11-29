"""EFATA-DG08 R03: proposal-only adapter, no payment, reservation or execution.
Trusted server snapshots only; not a route, IAM service, or billing ledger.
SEC-P0-001 remains closed for documents until independent ratification.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from orkio_v2.runtime.contracts import CanonicalTurnContext
from .dg08_marketplace_preflight import Candidate, ReviewContext, ReviewRecord, review_candidate

SCHEMA_VERSION = 'dg08.marketplace-proposal.v1-draft'
MAX_AGE = timedelta(seconds=30)
MAX_UNITS = 2**63 - 1

@dataclass(frozen=True, slots=True)
class Binding:
    tenant_id: str
    user_id: str
    thread_id: str
    execution_id: str
    correlation_id: str
    mission_id: str
    task_id: str
    agent_id: str
    candidate: Candidate

@dataclass(frozen=True, slots=True)
class GrantSnapshot:
    binding: Binding
    grant_id: str
    allowed: bool
    revoked: bool
    expires_at: datetime
    observed_at: datetime

@dataclass(frozen=True, slots=True)
class QuotaSnapshot:
    binding: Binding
    receipt_ref: str
    remaining_units: int
    observed_at: datetime
    expires_at: datetime
    unit: str = 'lab_budget_unit'

@dataclass(frozen=True, slots=True)
class MarketplaceProposal:
    binding: Binding
    review_id: str
    grant_ref: str
    quota_ref: str
    requested_units: int
    unit: str
    expires_at: datetime
    schema_version: str = SCHEMA_VERSION

@dataclass(frozen=True, slots=True)
class ProposalDecision:
    reason: str
    proposal: MarketplaceProposal | None = None

    @property
    def execution_allowed(self) -> bool:
        return False

    @property
    def charge_allowed(self) -> bool:
        return False

    @property
    def reservation_allowed(self) -> bool:
        return False


def _id(v):
    return isinstance(v, str) and 0 < len(v) <= 160 and all(33 <= ord(c) <= 126 for c in v)


def _aware(v):
    return isinstance(v, datetime) and v.utcoffset() is not None


def _fresh(now, observed, expiry):
    return _aware(observed) and _aware(expiry) and now - MAX_AGE <= observed <= now < expiry


def _units(v):
    return type(v) is int and 0 <= v <= MAX_UNITS


def propose(*, turn: CanonicalTurnContext, binding: Binding, now: datetime,
            trusted_catalog: tuple[Candidate, ...], review: ReviewRecord | None,
            grant: GrantSnapshot | None, quota: QuotaSnapshot | None,
            requested_units: int, enabled: bool = False) -> ProposalDecision:
    """Return a bounded draft for DG02; consumers must independently recheck IAM,
    actual artifact bytes, atomic quota reservation, revocation and executor policy.
    No caller-provided flag can clear SEC-P0-001. No provider callbacks are accepted.
    """
    deny = ProposalDecision
    if enabled is not True:
        return deny('DISABLED')
    if not isinstance(turn, CanonicalTurnContext) or not isinstance(binding, Binding) or not _aware(now):
        return deny('INVALID_CONTEXT')
    identity = (turn.tenant_id, turn.user_id, turn.thread_id, turn.execution_id, turn.request_id, turn.turn_owner_agent_id)
    expected = (binding.tenant_id, binding.user_id, binding.thread_id, binding.execution_id, binding.correlation_id, binding.agent_id)
    if (identity != expected or not all(map(_id, (*identity, binding.mission_id, binding.task_id)))
            or turn.ownership_locked is not True or turn.execution_allowed is not True):
        return deny('IDENTITY_OR_TURN_DENIED')
    if not isinstance(trusted_catalog, tuple) or any(not isinstance(c, Candidate) for c in trusted_catalog) or (review is not None and not isinstance(review, ReviewRecord)):
        return deny('INVALID_REVIEW_INPUT')
    result = review_candidate(candidate=binding.candidate, context=ReviewContext(turn.tenant_id, turn.user_id, now, True), trusted_catalog=trusted_catalog, record=review)
    if not result.eligible_for_review:
        return deny(result.reason)
    if 'documents.read' in binding.candidate.scopes:
        return deny('SEC_P0_001_DOCUMENT_SCOPE_BLOCKED')
    if not isinstance(grant, GrantSnapshot):
        return deny('IAM_GRANT_REQUIRED')
    if (grant.binding != binding or not _id(grant.grant_id) or grant.grant_id == review.approval_id
            or grant.allowed is not True or grant.revoked is not False or not _fresh(now, grant.observed_at, grant.expires_at)):
        return deny('IAM_GRANT_DENIED')
    if not _units(requested_units) or requested_units == 0:
        return deny('INVALID_REQUESTED_UNITS')
    if not isinstance(quota, QuotaSnapshot):
        return deny('QUOTA_SNAPSHOT_REQUIRED')
    if (quota.binding != binding or not _id(quota.receipt_ref) or quota.unit != 'lab_budget_unit'
            or not _units(quota.remaining_units) or not _fresh(now, quota.observed_at, quota.expires_at)):
        return deny('QUOTA_SNAPSHOT_DENIED')
    if quota.remaining_units < requested_units:
        return deny('QUOTA_INSUFFICIENT')
    expiry = min(review.expires_at, grant.expires_at, quota.expires_at, grant.observed_at + MAX_AGE, quota.observed_at + MAX_AGE)
    if expiry <= now:
        return deny('SNAPSHOT_EXPIRED')
    return ProposalDecision('ELIGIBLE_PROPOSAL_ONLY', MarketplaceProposal(binding, review.approval_id,
        grant.grant_id, quota.receipt_ref, requested_units, quota.unit, expiry))

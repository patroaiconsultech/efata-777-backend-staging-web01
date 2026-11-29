"""Executable D1-D6 proposal. NOT a runtime authorizer; no persistence or endpoint.

All records below are synthetic repository-owned fixtures. The decision is a
contract recommendation only: even a MATCH must not enable phase-0 reads.
"""
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class DocumentVersion:
    tenant_id: str
    document_id: str
    version: int
    purpose: str
    scope: str
    classification: str
    active: bool
    epoch: int
    owner_user_id: str | None = None


@dataclass(frozen=True)
class Context:
    tenant_id: str
    user_id: str
    agent_id: str
    principal_kind: str
    purpose: str
    audience: frozenset[str] | None
    active_members: frozenset[str]
    active_agents: frozenset[str]
    audience_future_safe: bool
    epoch: int


@dataclass(frozen=True)
class Grant:
    tenant_id: str
    document_id: str
    version: int
    purpose: str
    subject_kind: str
    subject_id: str
    requester: str
    approver: str
    status: str
    expires_at: datetime
    epoch: int
    policy_version: str = 'D1-D6-PROPOSAL-R04'


def evaluate_proposal(doc: DocumentVersion, ctx: Context, grants: tuple[Grant, ...], *,
                      authorized_approvers: frozenset[str], now: datetime,
                      current_epoch: int) -> str:
    """Pure model for review, NOT proof of canonical source, database or ACL."""
    deny = 'DENY_PROPOSED_CONTRACT'
    if not isinstance(now, datetime) or now.tzinfo is None:
        return deny
    if (doc.classification not in {'confidential','restricted'} or
        doc.scope not in {'PERSONAL','INSTITUTIONAL'} or doc.active is not True or
        not doc.tenant_id or not doc.document_id or type(doc.version) is not int or doc.version < 1 or
        ctx.tenant_id != doc.tenant_id or ctx.principal_kind != 'USER' or
        not ctx.user_id or not ctx.agent_id or ctx.purpose != doc.purpose or
        ctx.purpose not in {'chat','team','realtime'} or
        type(current_epoch) is not int or current_epoch < 1 or
        doc.epoch != current_epoch or ctx.epoch != current_epoch or
        not ctx.audience or ctx.user_id not in ctx.audience or
        not ctx.audience.issubset(ctx.active_members) or ctx.agent_id not in ctx.active_agents or
        ctx.audience_future_safe is not True or
        (doc.scope == "PERSONAL" and (doc.owner_user_id != ctx.user_id or ctx.audience != frozenset({ctx.user_id}))) or
        (doc.scope == "INSTITUTIONAL" and doc.owner_user_id is not None)):
        return deny
    needed = {('USER', subject) for subject in ctx.audience} | {('AGENT',ctx.agent_id)}
    valid = set()
    seen = set()
    for g in grants:
        # Ambiguous state for one binding is a denial, not a choice of ALLOW.
        if (g.tenant_id, g.document_id, g.version, g.purpose) == (doc.tenant_id, doc.document_id, doc.version, doc.purpose):
            binding = (g.subject_kind, g.subject_id)
            if binding in seen:
                return deny
            seen.add(binding)
        if (g.tenant_id != doc.tenant_id or g.document_id != doc.document_id or
            g.version != doc.version or g.purpose != doc.purpose or g.epoch != current_epoch or
            g.policy_version != 'D1-D6-PROPOSAL-R04' or g.status != 'APPROVED' or
            not g.requester or not g.approver or g.requester == g.approver or
            g.approver not in authorized_approvers or not g.subject_id or
            not isinstance(g.expires_at, datetime) or g.expires_at.tzinfo is None or g.expires_at <= now):
            continue
        valid.add((g.subject_kind,g.subject_id))
    return 'MATCH_PROPOSAL_ONLY_RUNTIME_DENY' if needed.issubset(valid) else deny

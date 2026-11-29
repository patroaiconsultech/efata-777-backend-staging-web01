"""EFATA-DG08 R05 consumer contract. No IAM issuer, routes or execution.
Only trusted composition may inject the DG06 port; no real producer wired.
A verified grant is advisory for this proposal, never an execution approval.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from .dg08_marketplace_quota import Binding, GrantSnapshot, ProposalDecision, _fresh, _id
from .dg08_marketplace_server import ServerPorts, preflight_server

SCHEMA = 'MarketplaceGrant.v1-draft'
PURPOSE = 'marketplace.proposal'

@dataclass(frozen=True, slots=True)
class GrantEvidence:
    snapshot: GrantSnapshot
    revision: int
    purpose: str
    evidence_ref: str
    schema: str = SCHEMA

class DG06GrantProvider(Protocol):
    def resolve(self, binding: Binding) -> GrantEvidence | None: ...
    def verify_current(self, binding: Binding, evidence: GrantEvidence) -> bool: ...

@dataclass(frozen=True, slots=True)
class VerifiedPorts:
    assignment: object = None
    catalog: object = None
    review: object = None
    quota: object = None
    iam: DG06GrantProvider | None = None


def _valid(e, b, now):
    return (type(e) is GrantEvidence and e.schema == SCHEMA and e.purpose == PURPOSE
            and type(e.revision) is int and 0 < e.revision <= 2**63-1
            and _id(e.evidence_ref) and type(e.snapshot) is GrantSnapshot
            and e.snapshot.binding == b and _id(e.snapshot.grant_id)
            and e.snapshot.allowed is True and e.snapshot.revoked is False
            and _fresh(now, e.snapshot.observed_at, e.snapshot.expires_at))


def preflight_verified(request, *, session, settings, ports: VerifiedPorts,
                       plan_scopes, clock=lambda: datetime.now(timezone.utc), enabled=False):
    """Internal only. Trusted bootstrap selects provider and quota adapter.
    Fixture providers are not proof of production authority. Recheck at return;
    future execution must perform its own atomic authorization and reservation.
    """
    deny = ProposalDecision
    if enabled is not True:
        return deny('DISABLED')
    if type(ports) is not VerifiedPorts or ports.iam is None:
        return deny('IAM_PROVIDER_UNAVAILABLE')
    try:
        provider = ports.iam
        if not callable(getattr(provider,'resolve',None)) or not callable(getattr(provider,'verify_current',None)):
            return deny('IAM_PROVIDER_UNAVAILABLE')
        resolved = []
        def grant(b):
            e = provider.resolve(b)
            if not _valid(e,b,clock()) or provider.verify_current(b,e) is not True:
                return None
            resolved.append(e)
            return e.snapshot
        result = preflight_server(request,session=session,settings=settings,
            ports=ServerPorts(ports.assignment,ports.catalog,ports.review,grant,ports.quota),
            plan_scopes=plan_scopes,clock=clock,enabled=True)
        if result.proposal is None:
            return result
        if len(resolved)!=1:
            return deny('IAM_GRANT_DENIED')
        e=resolved[0]; b=result.proposal.binding
        if not _valid(e,b,clock()) or provider.verify_current(b,e) is not True:
            return deny('IAM_GRANT_CHANGED')
        if clock() >= result.proposal.expires_at:
            return deny('SERVER_FACTS_EXPIRED')
        return result
    except Exception:
        return deny('SERVER_AUTHORITY_DENIED')

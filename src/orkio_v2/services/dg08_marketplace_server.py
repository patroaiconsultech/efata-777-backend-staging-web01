"""EFATA-DG08 R04. Internal proposal-only service; no route, billing or executor.
Ports are composed by trusted backend code, NEVER deserialized from requests.
Missing canonical IAM / quota producers deny by default. Not an IAM issuer.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from typing import Callable
from sqlalchemy.orm import Session
from orkio_v2.auth import Principal
from orkio_v2.billing.repository import entitlement_for_actor
from orkio_v2.runtime.contracts import CanonicalTurnContext
from orkio_v2.runtime.mission_lab import Mission, Task
from .authorization import resolve_provisioned_roles
from .dg08_marketplace_preflight import Candidate, ReviewRecord
from .dg08_marketplace_quota import (Binding, GrantSnapshot, QuotaSnapshot,
                                    ProposalDecision, propose, MAX_UNITS)

@dataclass(frozen=True, slots=True)
class ProposalRequest:
    plugin_id: str
    version: str
    artifact_sha256: str
    requested_units: int

@dataclass(frozen=True, slots=True)
class ServerAssignment:
    principal: Principal
    turn: CanonicalTurnContext
    mission: Mission
    task: Task

@dataclass(frozen=True, slots=True)
class CatalogArtifact:
    candidate: Candidate
    artifact: bytes  # inert, locally resolved bytes; never interpreted or executed

@dataclass(frozen=True, slots=True)
class ServerPorts:
    assignment: Callable[[], ServerAssignment] | None = None
    catalog: Callable[[str, str], tuple[CatalogArtifact, ...]] | None = None
    review: Callable[[Binding], ReviewRecord | None] | None = None
    grant: Callable[[Binding], GrantSnapshot | None] | None = None
    quota: Callable[[Binding, datetime], QuotaSnapshot | None] | None = None


def _db_time(value):
    # SQLite stores naive UTC for the existing UTC datetime columns. Only accept
    # this conversion from the DB adapter, never from client-supplied timestamps.
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def preflight_server(request: ProposalRequest, *, session: Session, settings,
                     ports: ServerPorts, plan_scopes: dict[str, frozenset[str]],
                     clock=lambda: datetime.now(timezone.utc), enabled=False):
    """Lookup all authority on server. No reservation, no activation, no charge.
    Caller must supply an authenticated assignment port, not request-derived identity.
    Fresh quota is advisory, never a guarantee; DG07 must recheck atomically later.
    No route is wired until DG00 ratifies G1. Exceptions fail closed without detail.
    """
    deny = ProposalDecision
    if enabled is not True:
        return deny('DISABLED')
    if type(request) is not ProposalRequest or type(request.requested_units) is not int or not 0 < request.requested_units <= MAX_UNITS:
        return deny('INVALID_REQUEST')
    if not all(type(v) is str and 0 < len(v) <= 100 for v in (request.plugin_id,request.version,request.artifact_sha256)):
        return deny('INVALID_REQUEST')
    if not all(callable(p) for p in (ports.assignment,ports.catalog,ports.review,ports.grant,ports.quota)):
        return deny('SERVER_AUTHORITY_UNAVAILABLE')
    try:
        now = clock()
        if not isinstance(now,datetime) or now.utcoffset() is None:
            return deny('INVALID_SERVER_CLOCK')
        a = ports.assignment()
        if not isinstance(a,ServerAssignment) or not isinstance(a.principal,Principal) or not isinstance(a.turn,CanonicalTurnContext) or not isinstance(a.mission,Mission) or not isinstance(a.task,Task):
            return deny('ASSIGNMENT_DENIED')
        p,t,m,k = a.principal,a.turn,a.mission,a.task
        if (p.tenant_id,p.user_id)!=(t.tenant_id,t.user_id) or m != Mission(m.mission_id,t.tenant_id,t.user_id,t.thread_id,t.turn_owner_agent_id,t.execution_id,t.request_id) or k.agent_id!=t.turn_owner_agent_id or k.capability!=request.plugin_id or t.ownership_locked is not True or t.execution_allowed is not True:
            return deny('ASSIGNMENT_DENIED')
        with session.no_autoflush:
            resolve_provisioned_roles(session,tenant_id=p.tenant_id,user_id=p.user_id,external_subject=p.external_subject,settings=settings)
            e=entitlement_for_actor(session,tenant_id=p.tenant_id,user_id=p.user_id)
            if e is None or e.status!='active' or (e.tenant_id,e.user_id)!=(p.tenant_id,p.user_id):
                return deny('ENTITLEMENT_DENIED')
            start,end=_db_time(e.starts_at),_db_time(e.expires_at)
            if start is None or end is None or not start<=now<end:
                return deny('ENTITLEMENT_DENIED')
            allowed=plan_scopes.get(e.plan_code,frozenset())
        entries=ports.catalog(request.plugin_id,request.version)
        if type(entries) is not tuple or len(entries)!=1 or not isinstance(entries[0],CatalogArtifact):
            return deny('CATALOG_PIN_MISMATCH')
        entry=entries[0]; c=entry.candidate
        if not isinstance(c,Candidate) or (c.plugin_id,c.version,c.artifact_sha256)!=(request.plugin_id,request.version,request.artifact_sha256) or type(entry.artifact) is not bytes or not 0<len(entry.artifact)<=16*1024*1024 or sha256(entry.artifact).hexdigest()!=c.artifact_sha256:
            return deny('CATALOG_PIN_MISMATCH')
        if not isinstance(c.scopes,frozenset) or not c.scopes or not c.scopes<=allowed:
            return deny('ENTITLEMENT_SCOPE_DENIED')
        # Global ACL gate remains shut even if a local grant allows document read.
        if 'documents.read' in c.scopes:
            return deny('SEC_P0_001_DOCUMENT_SCOPE_BLOCKED')
        b=Binding(t.tenant_id,t.user_id,t.thread_id,t.execution_id,t.request_id,m.mission_id,k.task_id,k.agent_id,c)
        review=ports.review(b)
        # Do not touch quota for an unreviewed or unauthorized request.
        from .dg08_marketplace_preflight import ReviewContext, review_candidate
        from .dg08_marketplace_quota import _fresh, _id
        if not isinstance(review,ReviewRecord): return deny('REVIEW_RECORD_REQUIRED')
        r=review_candidate(candidate=c,context=ReviewContext(t.tenant_id,t.user_id,now,True),trusted_catalog=(c,),record=review)
        if not r.eligible_for_review: return deny(r.reason)
        grant=ports.grant(b)
        if not isinstance(grant,GrantSnapshot) or grant.binding!=b or not _id(grant.grant_id) or grant.grant_id==review.approval_id or grant.allowed is not True or grant.revoked is not False or not _fresh(now,grant.observed_at,grant.expires_at):
            return deny('IAM_GRANT_DENIED')
        quota=ports.quota(b,now)
        result=propose(turn=t,binding=b,now=now,trusted_catalog=(c,),review=review,grant=grant,quota=quota,requested_units=request.requested_units,enabled=True)
        # Re-evaluate time before returning (slow backend must not extend TTL).
        later=clock()
        if later<now or later>=end or (result.proposal and later>=result.proposal.expires_at):
            return deny('SERVER_FACTS_EXPIRED')
        if result.proposal and result.proposal.expires_at>end:
            return replace(result,proposal=replace(result.proposal,expires_at=end))
        return result
    except Exception:
        # Deliberately do not disclose IDs, grants, DB errors or external subjects.
        return deny('SERVER_AUTHORITY_DENIED')

"""EFATA-DG08 R06: consumer of actual R05 DG06 ledger and DG07 lab store.
No runtime wiring, grant issuance, quota reservation, installation or billing.
Composition must occur in trusted lab bootstrap, not in a route or payload.
"""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from orkio_v2.services.dg06_approval_lab import ApprovalLedger, Intent, fingerprint
from orkio_v2.services.dg08_marketplace_server import ProposalRequest, ServerPorts, preflight_server
from orkio_v2.services.dg08_marketplace_quota import Binding, GrantSnapshot, ProposalDecision, _fresh, _id, _units
from dg08_quota_reader_r05 import R04QuotaReader
from worker_r04 import SyntheticStore
from pg_queue import task, task_scope, utc
from sqlalchemy import select

SCHEMA = 'MarketplaceEntitlement.v1-lab'


def request_digest(request):
    """Canonical payload for DG06 intent, including requested budget units."""
    if (type(request) is not ProposalRequest or not _units(request.requested_units)
            or request.requested_units == 0 or not all(type(x) is str and 0 < len(x) <= 100
                for x in (request.plugin_id,request.version,request.artifact_sha256))):
        raise ValueError('INVALID_REQUEST')
    return sha256(json.dumps([SCHEMA,request.plugin_id,request.version,request.artifact_sha256,
        request.requested_units],separators=(',',':'),ensure_ascii=True).encode()).hexdigest()


class TenantQuotaReader:
    """Read actual DG07 R05 quota_snapshot and R04 task/mission scope. Advisory only.
    Two reads are not an atomic reservation. Disagreement denies; no writes.
    """
    def __init__(self, store, fence):
        if type(store) is not SyntheticStore or store.engine.dialect.name != 'sqlite':
            raise PermissionError('DG07_SQLITE_LAB_ONLY')
        self.store=store
        if type(fence) is not int or fence<=0: raise ValueError("INVALID_FENCE")
        self.fence=fence
        self.scoped=R04QuotaReader(store)

    def read(self, binding, now):
        if type(binding) is not Binding: return None
        try:
            with self.store.engine.connect() as db:
                row=db.execute(select(task).where(task_scope(binding.tenant_id,binding.mission_id,binding.task_id))).mappings().one_or_none()
            if not row or row["state"]!="running" or row["fence"]!=self.fence or row["expiry"] is None or utc(row["expiry"])<=now:return None
            a=self.store.quota_snapshot(binding.tenant_id)
            if (a['version']!='QuotaSnapshot.v1' or a['authority']!='LAB_ONLY' or a['tenant']!=binding.tenant_id
                    or not all(_units(a[k]) for k in ('budget','spent','held','available'))
                    or a['available']!=a['budget']-a['spent']-a['held']): return None
            s=self.scoped(binding,now)
            if s is None or s.binding!=binding or s.remaining_units>a['available']:return None
            # Reject if tenant budget changed across scoped read.
            if self.store.quota_snapshot(binding.tenant_id)!=a:return None
            return s
        except Exception:return None


def preflight_ledger(request, *, session, settings, ledger, intent, store, catalog, review,
                     plan_scopes, clock=lambda:datetime.now(timezone.utc), lab_only=False):
    """Consume persisted approval; never create/approve an intent. No fallback.
    The caller's trusted bootstrap owns the ledger, intent and store; inputs to
    a future HTTP endpoint must not be allowed to select them. SQLite only.
    """
    deny=ProposalDecision
    if lab_only is not True:return deny('DISABLED')
    if type(ledger) is not ApprovalLedger or type(intent) is not Intent:
        return deny('IAM_LEDGER_UNAVAILABLE')
    if type(store) is not SyntheticStore or store.engine.dialect.name!='sqlite':
        return deny('QUOTA_PROVIDER_UNAVAILABLE')
    try:
        digest=request_digest(request)
        if intent.kind!='marketplace' or intent.payload_sha256!=digest:
            return deny('INTENT_PIN_MISMATCH')
        fingerprint(intent)
        started=clock()
        if not isinstance(started,datetime) or started.utcoffset() is None:
            return deny('INVALID_SERVER_CLOCK')
        # Producer itself checks assignment, membership, thread, fence, approver,
        # scope, expiry and persisted revocation. Do not convert to fake revision.
        read=ledger.marketplace_port(intent)
        quota=TenantQuotaReader(store,intent.fence)
        seen=[]
        clock_calls=0
        def server_clock():
            nonlocal clock_calls
            clock_calls+=1
            return started if clock_calls==1 else clock()
        def grant(b):
            s=read(b); now=clock()
            if (type(s) is not GrantSnapshot or s.binding!=b or not _id(s.grant_id)
                    or s.allowed is not True or s.revoked is not False
                    or not _fresh(now,s.observed_at,s.expires_at)
                    or now<started or now-started>timedelta(seconds=10)):
                return None
            seen.append(s)
            # Conservative freshness anchor: preflight_server evaluates at start,
            # before the ledger read. Never extend the actual observed TTL.
            return replace(s,observed_at=min(started,s.observed_at))
        result=preflight_server(request,session=session,settings=settings,
            ports=ServerPorts(ledger.assignment,catalog,review,grant,quota.read),
            plan_scopes=plan_scopes,clock=server_clock,enabled=True)
        if result.proposal is None:return result
        b=result.proposal.binding; now=clock()
        q=quota.read(b,now)
        if q is None or q.remaining_units<request.requested_units:return deny('QUOTA_CHANGED')
        current=read(b); final=clock()
        if (len(seen)!=1 or type(current) is not GrantSnapshot or current.binding!=b
                or current.grant_id!=seen[0].grant_id or current.expires_at!=seen[0].expires_at
                or current.allowed is not True or current.revoked is not False
                or not _fresh(final,current.observed_at,current.expires_at)
                or final<now or final>=result.proposal.expires_at):return deny('IAM_GRANT_CHANGED')
        return result
    except Exception:return deny('SERVER_AUTHORITY_DENIED')

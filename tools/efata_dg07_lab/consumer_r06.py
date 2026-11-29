"""DG07 R06 consumer adapter to actual R05 DG06/DG08 lab interfaces.
Server-composed only. No route, no executable approval, no external effects.
Cross-database revocation is not atomic: all positive observations advisory.
"""
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha256
import json
from sqlalchemy import select, func
from pg_queue import task, mission, scope, task_scope
from worker_r04 import SyntheticStore, reservation, plan
from orkio_v2.services.dg06_approval_lab import ApprovalLedger, Intent, fingerprint
from orkio_v2.services.dg08_marketplace_quota import Binding, QuotaSnapshot, _fresh, _aware


@dataclass(frozen=True)
class ExecutionObservation:
    status: str
    approval_ref: str | None = None
    execution_allowed: bool = False


class DurableConsumer:
    def __init__(self, store, ledger, intent, *, lab_only=False):
        if (lab_only is not True or type(store) is not SyntheticStore or
                type(ledger) is not ApprovalLedger or type(intent) is not Intent):
            raise PermissionError('TRUSTED_LAB_COMPOSITION_REQUIRED')
        fingerprint(intent)
        self._store, self._ledger, self._intent = store, ledger, intent

    def _snapshot(self, binding):
        """Read under existing tenant lock; no mutation or execution claim."""
        if type(binding) is not Binding or binding != self._intent.binding:
            raise PermissionError('BINDING_DENIED')
        t,m,k = binding.tenant_id,binding.mission_id,binding.task_id
        s=self._store
        with s.engine.begin() as db:
            quota=s._guard(db,t)
            mr=s._q._mission(db,t,m)
            tr=db.execute(select(task).where(task_scope(t,m,k)).with_for_update()).mappings().one()
            p=db.execute(select(plan).where(scope(plan,t,m),plan.c.task==k)).mappings().one()
            now=s._q._now(db)
            from pg_queue import utc
            if (mr['state']!='active' or tr['state']!='running' or tr['fence']!=self._intent.fence
                    or utc(tr['expiry'])<=utc(now)):
                raise PermissionError('DURABLE_ASSIGNMENT_DENIED')
            held=reservation.c.state=='held'
            th=db.scalar(select(func.coalesce(func.sum(reservation.c.amount),0)).where(reservation.c.tenant==t,held))
            mh=db.scalar(select(func.coalesce(func.sum(reservation.c.amount),0)).where(scope(reservation,t,m),held))
            available=min(quota['budget']-quota['spent']-th,mr['budget']-mr['spent']-mh)
            if available<0: raise PermissionError('QUOTA_INCONSISTENT')
            return available,tr['fence'],tr['checkpoint'],utc(now),utc(tr['expiry'])

    def observe_execution(self):
        """R05 producer intentionally returns execution_allowed=False. Never claim work."""
        try:
            if self._intent.kind!='execution': return ExecutionObservation('PURPOSE_DENIED')
            a=self._ledger.execution_approval(self._intent)
            if a is None: return ExecutionObservation('APPROVAL_DENIED')
            self._snapshot(self._intent.binding)
            if self._ledger.execution_approval(self._intent)!=a:
                return ExecutionObservation('APPROVAL_CHANGED')
            return ExecutionObservation('APPROVAL_OBSERVED_NOT_EXECUTABLE',a.approval_id)
        except Exception:
            return ExecutionObservation('AUTHORITY_DENIED')

    def quota(self,binding,now):
        """DG08 ServerPorts.quota signature. Conservative tenant+mission headroom.
        Revalidate approval after database read. Snapshot is advisory (10s max).
        """
        try:
            if self._intent.kind!='marketplace' or not _aware(now):return None
            if type(binding) is not Binding or binding!=self._intent.binding:return None
            read=self._ledger.marketplace_port(self._intent)
            grant=read(binding)
            if (grant is None or grant.binding!=binding or grant.allowed is not True or grant.revoked is not False
                    or not _fresh(now,grant.observed_at,grant.expires_at)):return None
            available,fence,checkpoint,observed,lease_expiry=self._snapshot(binding)
            again=read(binding)
            if (again is None or again.binding!=binding or again.grant_id!=grant.grant_id or again.allowed is not True or again.revoked is not False
                    or not _fresh(now,observed,observed+timedelta(seconds=10))
                    or not _fresh(now,again.observed_at,again.expires_at)):
                return None
            expiry=min(grant.expires_at,again.expires_at,observed+timedelta(seconds=10),lease_expiry)
            if expiry<=now:return None
            ref=sha256(json.dumps([fingerprint(self._intent),grant.grant_id,available,fence,checkpoint,observed.isoformat()],separators=(',',':')).encode()).hexdigest()
            return QuotaSnapshot(binding,'dg07-advisory:'+ref,available,observed,expiry)
        except Exception:
            return None

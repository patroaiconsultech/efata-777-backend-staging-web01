"""DG07 R04: isolated synthetic worker, no runtime/IAM/provider integration.
All R04 writers must use this facade and lock tenant -> mission -> task.
SQLite requires serialized writer transactions (test harness only).
"""
from datetime import timedelta
from sqlalchemy import (MetaData, Table, Column, String, BigInteger, Integer, Boolean,
                        ForeignKeyConstraint, CheckConstraint, select, insert, update, func, and_, or_)
from pg_queue import (Queue, Lease, tenant_budget, mission, task, receipt, outbox,
                      scope, task_scope, ident, number, utc)

# Additive proposal; separate from R03 metadata and official Alembic graph.
extra = MetaData()
control = Table('dg07_r04_control', extra,
    Column('tenant', String(128), primary_key=True),
    Column('killed', Boolean, nullable=False),
    ForeignKeyConstraint(['tenant'], [tenant_budget.c.tenant]))
plan = Table('dg07_r04_plan', extra,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('task', String(128), primary_key=True), Column('steps', Integer, nullable=False),
    Column('unit_cost', BigInteger, nullable=False),
    ForeignKeyConstraint(['tenant','mission','task'], [task.c.tenant,task.c.mission,task.c.task]),
    CheckConstraint('steps BETWEEN 1 AND 100 AND unit_cost >= 0'))
reservation = Table('dg07_r04_reservation', extra,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('task', String(128), primary_key=True), Column('step', BigInteger, primary_key=True),
    Column('fence', BigInteger, primary_key=True), Column('owner', String(128), nullable=False),
    Column('amount', BigInteger, nullable=False), Column('actual', BigInteger), Column('state', String(16), nullable=False),
    ForeignKeyConstraint(['tenant','mission','task'], [plan.c.tenant,plan.c.mission,plan.c.task]),
    CheckConstraint('step > 0 AND fence > 0 AND amount >= 0'),
    CheckConstraint("(state = 'settled' AND actual IS NOT NULL AND actual >= 0 AND actual <= amount) OR (state IN ('held','released') AND actual IS NULL)"))


def key(tab,l):
    return and_(scope(tab,l.tenant,l.mission),tab.c.task==l.task)

class SyntheticStore:
    """Trusted lab harness only. Never expose these methods as public endpoints.
    No grant from payload: plans and controls are initialized by lab setup.
    Real authorization is deliberately absent, not simulated as a production grant.
    """
    def __init__(self, engine, *, sqlite_lab=False, clock=None):
        self._q=Queue(engine,sqlite_lab=sqlite_lab,clock=clock,enforce_tenant_budget=True)
        self.engine=engine

    def seed_tenant(self,t,budget):
        ident(t); number(budget)
        with self.engine.begin() as db:
            self._q._configure_tenant(db,t,budget)
            if db.scalar(select(control.c.tenant).where(control.c.tenant==t)) is None:
                if db.scalar(select(func.count()).select_from(mission).where(mission.c.tenant==t)):
                    raise ValueError('EXCLUSIVE_R04_TENANT_REQUIRED')
                db.execute(insert(control).values(tenant=t,killed=False))

    def _guard(self,db,t):
        quota=self._q._tenant(db,t)
        c=db.execute(select(control).where(control.c.tenant==t).with_for_update()).mappings().one_or_none()
        if c is None or c['killed']: raise ValueError('LAB_DISABLED')
        return quota

    def seed_task(self,t,m,tid,budget,steps,unit_cost,max_attempts=3):
        """Immutable synthetic fixture; no caller-controlled execution spec at tick."""
        ident(t,m,tid); number(budget); number(steps,1,100); number(unit_cost); number(max_attempts,1,100)
        with self.engine.begin() as db:
            self._guard(db,t)
            old=db.execute(select(mission).where(scope(mission,t,m)).with_for_update()).mappings().one_or_none()
            if old is None:
                db.execute(insert(mission).values(tenant=t,mission=m,budget=budget,spent=0,state='active'))
                self._q._event(db,t,m,'MissionCreated',{})
            elif old['budget']!=budget or old['state']!='active': raise ValueError('MISSION_CONFLICT')
            elif not db.scalar(select(func.count()).select_from(plan).where(scope(plan,t,m))): raise ValueError('EXCLUSIVE_R04_MISSION_REQUIRED')
            l=Lease(t,m,tid,'seed',0,0)
            p=db.execute(select(plan).where(key(plan,l))).mappings().one_or_none()
            if p:
                a=db.scalar(select(task.c.max_attempts).where(task_scope(t,m,tid)))
                if (p['steps'],p['unit_cost'],a)!=(steps,unit_cost,max_attempts): raise ValueError('PLAN_IMMUTABLE')
                return
            db.execute(insert(task).values(tenant=t,mission=m,task=tid,state='queued',fence=0,owner=None,expiry=None,ready=self._q._now(db),checkpoint=0,attempts=0,max_attempts=max_attempts))
            db.execute(insert(plan).values(tenant=t,mission=m,task=tid,steps=steps,unit_cost=unit_cost))
            self._q._event(db,t,m,'TaskQueued',{'task':tid})

    def _release(self,db,l):
        db.execute(update(reservation).where(key(reservation,l),reservation.c.state=='held').values(state='released'))

    def claim(self,t,m,worker,ttl=30,*,task_id=None,expected_fence=None):
        """Optional exact task + next fence for authorized consumer composition.
        Selection and fence comparison happen under the existing tenant lock.
        The generic laboratory interface is retained; this is not IAM authority.
        """
        ident(t,m,worker); number(ttl,1,3600)
        if (task_id is None)!=(expected_fence is None): raise ValueError('EXACT_CLAIM_REQUIRED')
        if task_id is not None: ident(task_id); number(expected_fence,1)
        with self.engine.begin() as db:
            self._guard(db,t)
            if self._q._mission(db,t,m)['state']!='active': return None
            now=self._q._now(db)
            query=(select(task).where(scope(task,t,m),
                or_(and_(task.c.state=='queued',task.c.ready<=now),and_(task.c.state=='running',task.c.expiry<=now)))
                .where(select(plan.c.task).where(plan.c.tenant==task.c.tenant,plan.c.mission==task.c.mission,plan.c.task==task.c.task).exists())
                .order_by(task.c.ready,task.c.task).with_for_update(skip_locked=True))
            if task_id is not None:
                query=query.where(task.c.task==task_id,task.c.fence==expected_fence-1)
            rows=db.execute(query).mappings().all()
            for r in rows:
                l=Lease(t,m,r['task'],worker,r['fence']+1,r['checkpoint'])
                if r['state']=='running': self._release(db,l)
                if r['attempts']>=r['max_attempts']:
                    db.execute(update(task).where(task_scope(t,m,l.task)).values(state='failed',owner=None,expiry=None))
                    self._q._event(db,t,m,'WorkFailed',{'task':l.task,'reason':'LEASE_EXHAUSTED'}); continue
                db.execute(update(task).where(task_scope(t,m,l.task)).values(state='running',owner=worker,expiry=now+timedelta(seconds=ttl),fence=l.fence,attempts=r['attempts']+1))
                self._q._event(db,t,m,'LeaseGranted',{'task':l.task,'fence':l.fence}); return l
            return None

    def _active(self,db,l):
        quota=self._guard(db,l.tenant)
        r,q,now=self._q._active(db,l)
        p=db.execute(select(plan).where(key(plan,l))).mappings().one()
        if q['checkpoint']!=l.checkpoint or q['checkpoint']>=p['steps']: raise ValueError('CHECKPOINT_MISMATCH')
        return quota,r,q,now,p

    def heartbeat(self,l,ttl=30):
        number(ttl,1,3600)
        with self.engine.begin() as db:
            _,_,_,now,_=self._active(db,l)
            db.execute(update(task).where(task_scope(l.tenant,l.mission,l.task)).values(expiry=now+timedelta(seconds=ttl)))

    def _rid(self,l):
        return and_(key(reservation,l),reservation.c.step==l.checkpoint+1,reservation.c.fence==l.fence)

    def reserve(self,l):
        with self.engine.begin() as db:
            quota,r,q,now,p=self._active(db,l)
            old=db.execute(select(reservation).where(self._rid(l))).mappings().one_or_none()
            if old:
                if old['state']!='held' or old['owner']!=l.owner: raise ValueError('RESERVATION_CONFLICT')
                return True
            cost=p['unit_cost']; held=reservation.c.state=='held'
            total=db.scalar(select(func.coalesce(func.sum(reservation.c.amount),0)).where(reservation.c.tenant==l.tenant,held))
            local=db.scalar(select(func.coalesce(func.sum(reservation.c.amount),0)).where(scope(reservation,l.tenant,l.mission),held))
            if cost>quota['budget']-quota['spent']-total or cost>r['budget']-r['spent']-local:
                # Fail closed: no auto-retry of denied budget. Explicit new approval flow is pending.
                db.execute(update(task).where(task_scope(l.tenant,l.mission,l.task)).values(state='failed',owner=None,expiry=None,ready=now))
                self._q._event(db,l.tenant,l.mission,'ApprovalRequested',{'task':l.task,'reason':'RESERVATION_BUDGET'}); return False
            db.execute(insert(reservation).values(tenant=l.tenant,mission=l.mission,task=l.task,step=l.checkpoint+1,fence=l.fence,owner=l.owner,amount=cost,actual=None,state='held'))
            self._q._event(db,l.tenant,l.mission,'UsageReserved',{'task':l.task,'step':l.checkpoint+1,'fence':l.fence,'amount':cost}); return True

    def settle(self,l,actual,*,reject_replay=False,lab_evidence=None):
        """Atomic synthetic consumption; no external side effects or provider reconciliation."""
        number(actual); t,m,tid=l.tenant,l.mission,l.task; ident(t,m,tid,l.owner); number(l.fence,1)
        if lab_evidence is not None:
            # Evidence metadata only, never a source of authorization. The trusted
            # consumer must resolve and verify it before entering this lab store.
            import re
            if (actual != 0 or reject_replay is not True or type(lab_evidence) is not dict or
                    set(lab_evidence) != {'approval_ref','intent_sha256','payload_sha256'} or
                    any(type(v) is not str or not re.fullmatch(r'[0-9a-f]{64}' if k.endswith('sha256') else r'[0-9a-f]{32}',v)
                        for k,v in lab_evidence.items())):
                raise ValueError('INVALID_LAB_EVIDENCE')
        with self.engine.begin() as db:
            self._guard(db,t)
            if self._q._mission(db,t,m)['state']!='active': raise ValueError('MISSION_INACTIVE')
            old=db.execute(select(reservation).where(self._rid(l))).mappings().one_or_none()
            if old and old['state']=='settled':
                if reject_replay: raise ValueError('DUPLICATE_SETTLEMENT')
                if old['owner']!=l.owner or old['actual']!=actual: raise ValueError('IDEMPOTENCY_CONFLICT')
                return db.scalar(select(receipt.c.receipt_id).where(key(receipt,l),receipt.c.step==l.checkpoint+1,receipt.c.fence==l.fence))
            quota,r,q,now,p=self._active(db,l)
            if not old or old['state']!='held' or old['owner']!=l.owner: raise ValueError('RESERVATION_REQUIRED')
            if actual>old['amount'] or actual>quota['budget']-quota['spent'] or actual>r['budget']-r['spent']: raise ValueError('BUDGET_EXCEEDED')
            step=l.checkpoint+1; final=step==p['steps']; rid=f'{step}:{l.fence}'
            db.execute(update(reservation).where(self._rid(l)).values(state='settled',actual=actual))
            db.execute(insert(receipt).values(tenant=t,mission=m,task=tid,step=step,cost=actual,final=int(final),yield_after=int(not final),fence=l.fence,owner=l.owner,receipt_id=rid))
            db.execute(update(tenant_budget).where(tenant_budget.c.tenant==t).values(spent=quota['spent']+actual))
            db.execute(update(mission).where(scope(mission,t,m)).values(spent=r['spent']+actual))
            db.execute(update(task).where(task_scope(t,m,tid)).values(checkpoint=step,state='done' if final else 'queued',owner=None,expiry=None,ready=now,attempts=0))
            payload={'task':tid,'step':step,'receipt_id':rid,'cost':actual}
            if lab_evidence is not None:
                if not final or p['steps']!=1 or p['unit_cost']!=0: raise ValueError('SYNTHETIC_PLAN_REQUIRED')
                payload.update(fence=l.fence,lab_authorization=dict(lab_evidence),execution_allowed=False)
            self._q._event(db,t,m,'WorkCompleted' if final else 'CheckpointCommitted',payload)
            # Tenant control + mission + task remain locked through commit; recheck time after writes.
            if utc(q['expiry'])<=utc(self._q._now(db)): raise ValueError('STALE_OR_INACTIVE_LEASE')
            return rid

    def cancel(self,t,m):
        ident(t,m)
        with self.engine.begin() as db:
            self._guard(db,t); r=self._q._mission(db,t,m)
            if not db.scalar(select(func.count()).select_from(plan).where(scope(plan,t,m))): raise ValueError('PLAN_REQUIRED')
            if r['state']=='revoked': return
            db.execute(update(reservation).where(scope(reservation,t,m),reservation.c.state=='held').values(state='released'))
            db.execute(update(mission).where(scope(mission,t,m)).values(state='revoked'))
            db.execute(update(task).where(scope(task,t,m),task.c.state.in_(['running','queued'])).values(state='revoked',owner=None,expiry=None))
            self._q._event(db,t,m,'MissionRevoked',{})

    def kill(self,t):
        """Irreversible in this lab API. Persistently deny new claims/reservations/settlements."""
        ident(t)
        with self.engine.begin() as db:
            self._q._tenant(db,t)
            c=db.execute(select(control).where(control.c.tenant==t).with_for_update()).mappings().one()
            if c['killed']: return
            db.execute(update(control).where(control.c.tenant==t).values(killed=True))
            db.execute(update(reservation).where(reservation.c.tenant==t,reservation.c.state=='held').values(state='released'))
            for m in db.execute(select(mission.c.mission).where(mission.c.tenant==t,mission.c.state!='revoked',select(plan.c.task).where(plan.c.tenant==mission.c.tenant,plan.c.mission==mission.c.mission).exists()).order_by(mission.c.mission)).scalars().all():
                self._q._mission(db,t,m)
                db.execute(update(mission).where(scope(mission,t,m)).values(state='revoked'))
                db.execute(update(task).where(scope(task,t,m),task.c.state.in_(['running','queued'])).values(state='revoked',owner=None,expiry=None))
                self._q._event(db,t,m,'TenantKillSwitch',{})

    def reap_expired(self,t,limit=100):
        """Bounded operator-driven recovery, not a scheduler or provider refund."""
        ident(t); number(limit,1,100)
        with self.engine.begin() as db:
            self._guard(db,t); now=self._q._now(db)
            # Lock order: tenant then mission then task. No external calls.
            rows=db.execute(select(task.c.mission,task.c.task).where(task.c.tenant==t,
                task.c.state=='running',task.c.expiry<=now,
                select(plan.c.task).where(plan.c.tenant==task.c.tenant,plan.c.mission==task.c.mission,plan.c.task==task.c.task).exists())
                .order_by(task.c.mission,task.c.task).limit(limit)).all()
            for mid,tid in rows:
                m=self._q._mission(db,t,mid)
                r=db.execute(select(task).where(task_scope(t,mid,tid)).with_for_update()).mappings().one()
                if r['state']!='running' or utc(r['expiry'])>utc(now): continue
                l=Lease(t,mid,tid,r['owner'],r['fence'],r['checkpoint'])
                self._release(db,l)
                state='revoked' if m['state']!='active' else ('failed' if r['attempts']>=r['max_attempts'] else 'queued')
                db.execute(update(task).where(task_scope(t,mid,tid)).values(state=state,owner=None,expiry=None,ready=now))
                self._q._event(db,t,mid,'LeaseExpired',{'task':tid,'fence':l.fence,'state':state})
            return len(rows)

    def quota_snapshot(self,t):
        """Trusted lab-only read; consumers require server authorization before calling."""
        ident(t)
        with self.engine.begin() as db:
            q=self._guard(db,t)
            held=db.scalar(select(func.coalesce(func.sum(reservation.c.amount),0)).where(reservation.c.tenant==t,reservation.c.state=='held'))
            if held>q['budget']-q['spent']: raise ValueError('QUOTA_INCONSISTENT')
            return {'version':'QuotaSnapshot.v1','tenant':t,'budget':q['budget'],'spent':q['spent'],'held':held,'available':q['budget']-q['spent']-held,'authority':'LAB_ONLY'}

    def outbox_page(self,t,m,after=0):
        """Trusted lab consumer: immutable rows, cursor scoped to tenant/mission.
        Not an external delivery/ACK protocol or an authenticated history API.
        """
        ident(t,m); number(after)
        with self.engine.begin() as db:
            self._guard(db,t)
            if self._q._mission(db,t,m)['state']!='active': raise ValueError('MISSION_INACTIVE')
            if not db.scalar(select(func.count()).select_from(plan).where(scope(plan,t,m))): raise ValueError('PLAN_REQUIRED')
            return [dict(r) for r in db.execute(select(outbox).where(scope(outbox,t,m),outbox.c.seq>after).order_by(outbox.c.seq).limit(100)).mappings()]

    def tick(self,t,m,worker,ttl=30):
        """One bounded synthetic step, never starts a loop or opens network."""
        l=self.claim(t,m,worker,ttl)
        if l is None: return 'IDLE'
        if not self.reserve(l): return 'APPROVAL_REQUIRED'
        with self.engine.connect() as db:
            cost=db.scalar(select(reservation.c.amount).where(self._rid(l)))
        return self.settle(l,cost)

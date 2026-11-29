"""DG07 R02: proposed SQLAlchemy durable queue. NOT wired into runtime.
Trusted server caller only; SQLite is sequential test mode, not deployment.
No external effects, worker or provider invocation in this module.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from sqlalchemy import (MetaData, Table, Column, String, BigInteger, Integer,
                        DateTime, Text, ForeignKeyConstraint, CheckConstraint,
                        UniqueConstraint, select, update, insert, func, and_, or_, inspect, text)

metadata = MetaData()
tenant_budget = Table('dg07_tenant_budget', metadata,
    Column('tenant', String(128), primary_key=True),
    Column('budget', BigInteger, nullable=False), Column('spent', BigInteger, nullable=False),
    CheckConstraint('budget >= 0 AND spent >= 0 AND spent <= budget'))
mission = Table('dg07_mission', metadata,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('budget', BigInteger, nullable=False), Column('spent', BigInteger, nullable=False),
    Column('state', String(24), nullable=False),
    CheckConstraint('budget >= 0 AND spent >= 0 AND spent <= budget'),
    CheckConstraint("state IN ('active','approval_required','revoked')"))
task = Table('dg07_task', metadata,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('task', String(128), primary_key=True), Column('state', String(24), nullable=False),
    Column('fence', BigInteger, nullable=False), Column('owner', String(128)),
    Column('expiry', DateTime(timezone=True)), Column('ready', DateTime(timezone=True), nullable=False),
    Column('checkpoint', BigInteger, nullable=False), Column('attempts', Integer, nullable=False),
    Column('max_attempts', Integer, nullable=False),
    ForeignKeyConstraint(['tenant','mission'], ['dg07_mission.tenant','dg07_mission.mission']),
    CheckConstraint('fence >= 0 AND checkpoint >= 0 AND attempts >= 0 AND max_attempts BETWEEN 1 AND 100 AND attempts <= max_attempts'),
    CheckConstraint("state IN ('queued','running','done','failed','revoked')"),
    CheckConstraint("(state = 'running' AND owner IS NOT NULL AND expiry IS NOT NULL) OR (state <> 'running' AND owner IS NULL AND expiry IS NULL)"))
receipt = Table('dg07_receipt', metadata,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('task', String(128), primary_key=True), Column('step', BigInteger, primary_key=True),
    Column('cost', BigInteger, nullable=False), Column('final', Integer, nullable=False), Column('yield_after', Integer, nullable=False),
    Column('fence', BigInteger, nullable=False), Column('owner', String(128), nullable=False), Column('receipt_id', String(256), nullable=False),
    ForeignKeyConstraint(['tenant','mission','task'], ['dg07_task.tenant','dg07_task.mission','dg07_task.task']),
    CheckConstraint('cost >= 0 AND step > 0 AND final IN (0,1) AND yield_after IN (0,1) AND final + yield_after <= 1 AND fence > 0'))
outbox = Table('dg07_outbox', metadata,
    Column('tenant', String(128), primary_key=True), Column('mission', String(128), primary_key=True),
    Column('seq', BigInteger, primary_key=True), Column('kind', String(48), nullable=False),
    Column('payload', Text, nullable=False), Column('created', DateTime(timezone=True), nullable=False),
    ForeignKeyConstraint(['tenant','mission'], ['dg07_mission.tenant','dg07_mission.mission']))

@dataclass(frozen=True)
class Lease:
    tenant: str
    mission: str
    task: str
    owner: str
    fence: int
    checkpoint: int


def ident(*values):
    if any(type(v) is not str or not v.strip() or len(v)>128 for v in values):
        raise ValueError('INVALID_ID')


def number(v, low=0, high=2**63-1):
    if type(v) is not int or not low<=v<=high:
        raise ValueError('INVALID_NUMBER')


def utc(v):
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v


def scope(table, tenant, mid):
    return and_(table.c.tenant==tenant,table.c.mission==mid)


def task_scope(tenant,mid,tid):
    return and_(scope(task,tenant,mid),task.c.task==tid)


def claim_statement(tenant,mid,now):
    return select(task).where(scope(task,tenant,mid),task.c.attempts<task.c.max_attempts,
        or_(and_(task.c.state=='queued',task.c.ready<=now),
            and_(task.c.state=='running',task.c.expiry<=now))).order_by(task.c.ready,task.c.task).limit(1).with_for_update(skip_locked=True)


class Queue:
    def __init__(self, engine, *, sqlite_lab=False, clock=None, enforce_tenant_budget=False):
        if engine.dialect.name!='postgresql' and not (sqlite_lab and engine.dialect.name=='sqlite'):
            raise ValueError('POSTGRES_REQUIRED')
        if clock is not None and engine.dialect.name!='sqlite':
            raise ValueError('CLOCK_OVERRIDE_LAB_ONLY')
        self.engine,self.clock=engine,clock
        self.enforce_tenant_budget=enforce_tenant_budget

    def _now(self,db):
        if self.clock: return self.clock()
        if db.dialect.name=='postgresql': return db.scalar(select(func.clock_timestamp()))
        return datetime.now(timezone.utc)

    def _configure_tenant(self,db,t,budget):
        from sqlalchemy.dialects.postgresql import insert as pi
        from sqlalchemy.dialects.sqlite import insert as si
        db.execute((pi if db.dialect.name=='postgresql' else si)(tenant_budget).values(tenant=t,budget=budget,spent=0).on_conflict_do_nothing(index_elements=['tenant']))
        row=self._tenant(db,t)
        if row['budget']!=budget: raise ValueError('TENANT_BUDGET_IMMUTABLE')

    def _legacy_guard(self,db,t):
        # In the combined schema ALL R03 writers must lock the same tenant row
        # as R04 before checking the permanent ownership marker. Schema installation
        # requires stopped writers; the standalone legacy SQLite test schema is separate.
        ident(t)
        if not inspect(db).has_table('dg07_r04_control'):
            if db.dialect.name!='sqlite': raise ValueError('WRITER_CONTROL_SCHEMA_REQUIRED')
            return
        if not self.enforce_tenant_budget: raise ValueError('TENANT_BUDGET_REQUIRED')
        self._tenant(db,t)
        if db.execute(text('SELECT tenant FROM dg07_r04_control WHERE tenant=:tenant'),{'tenant':t}).first() is not None:
            raise ValueError('R04_EXCLUSIVE_TENANT')

    def configure_tenant(self,t,budget):
        ident(t); number(budget)
        with self.engine.begin() as db:
            self._configure_tenant(db,t,budget)
            self._legacy_guard(db,t)

    def _tenant(self,db,t):
        if db.dialect.name=='postgresql' and db.get_isolation_level()!='READ COMMITTED':
            raise ValueError('READ_COMMITTED_REQUIRED')
        row=db.execute(select(tenant_budget).where(tenant_budget.c.tenant==t).with_for_update()).mappings().one_or_none()
        if row is None: raise ValueError('TENANT_BUDGET_REQUIRED')
        return row

    def _mission(self,db,t,m):
        ident(t,m)
        if self.enforce_tenant_budget: self._tenant(db,t)
        r=db.execute(select(mission).where(scope(mission,t,m)).with_for_update()).mappings().one_or_none()
        if r is None: raise KeyError('MISSION_NOT_FOUND')
        return r

    def _event(self,db,t,m,kind,payload):
        # Caller always holds mission row lock. No external publish here.
        seq=db.scalar(select(func.coalesce(func.max(outbox.c.seq),0)).where(scope(outbox,t,m)))+1
        db.execute(insert(outbox).values(tenant=t,mission=m,seq=seq,kind=kind,payload=json.dumps(payload,sort_keys=True),created=self._now(db)))

    def create_mission(self,t,m,budget):
        ident(t,m); number(budget)
        # PG conflict handling avoids concurrent create race; SQLite only sequential lab.
        from sqlalchemy.dialects.postgresql import insert as pi
        from sqlalchemy.dialects.sqlite import insert as si
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            if self.enforce_tenant_budget: self._tenant(db,t)
            stmt=(pi if db.dialect.name=='postgresql' else si)(mission).values(tenant=t,mission=m,budget=budget,spent=0,state='active').on_conflict_do_nothing(index_elements=['tenant','mission'])
            result=db.execute(stmt)
            r=self._mission(db,t,m)
            if r['budget']!=budget: raise ValueError('IDEMPOTENCY_CONFLICT')
            if result.rowcount==1: self._event(db,t,m,'MissionCreated',{})

    def submit(self,t,m,tid,max_attempts=3):
        ident(t,m,tid); number(max_attempts,1,100)
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            r=self._mission(db,t,m)
            old=db.execute(select(task).where(task_scope(t,m,tid))).mappings().one_or_none()
            if old:
                if old['max_attempts']!=max_attempts: raise ValueError('IDEMPOTENCY_CONFLICT')
                return
            if r['state']!='active': raise ValueError('MISSION_INACTIVE')
            db.execute(insert(task).values(tenant=t,mission=m,task=tid,state='queued',fence=0,owner=None,expiry=None,ready=self._now(db),checkpoint=0,attempts=0,max_attempts=max_attempts))
            self._event(db,t,m,'TaskQueued',{'task':tid})

    def claim(self,t,m,worker,ttl=30):
        ident(t,m,worker); number(ttl,1,3600)
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            if self._mission(db,t,m)['state']!='active': return None
            now=self._now(db)
            exhausted=db.execute(select(task.c.task).where(scope(task,t,m),task.c.state=='running',task.c.expiry<=now,task.c.attempts>=task.c.max_attempts)).scalars().all()
            for tid in exhausted:
                db.execute(update(task).where(task_scope(t,m,tid)).values(state='failed',owner=None,expiry=None))
                self._event(db,t,m,'WorkFailed',{'task':tid,'reason':'LEASE_EXHAUSTED'})
            r=db.execute(claim_statement(t,m,now)).mappings().one_or_none()
            if not r: return None
            f=r['fence']+1
            db.execute(update(task).where(task_scope(t,m,r['task'])).values(state='running',owner=worker,expiry=now+timedelta(seconds=ttl),fence=f,attempts=r['attempts']+1))
            self._event(db,t,m,'LeaseGranted',{'task':r['task'],'fence':f})
            return Lease(t,m,r['task'],worker,f,r['checkpoint'])

    def _active(self,db,l):
        ident(l.tenant,l.mission,l.task,l.owner); number(l.fence,1)
        r=self._mission(db,l.tenant,l.mission)
        q=db.execute(select(task).where(task_scope(l.tenant,l.mission,l.task)).with_for_update()).mappings().one_or_none()
        now=self._now(db)
        if r['state']!='active' or not q or q['state']!='running' or q['owner']!=l.owner or q['fence']!=l.fence or utc(q['expiry'])<=utc(now):
            raise ValueError('STALE_OR_INACTIVE_LEASE')
        return r,q,now

    def preflight(self,l,cost):
        number(cost)
        with self.engine.begin() as db:
            self._legacy_guard(db,l.tenant)
            r,_,_=self._active(db,l)
            quota=self._tenant(db,l.tenant) if self.enforce_tenant_budget else None
            return cost<=r['budget']-r['spent'] and (quota is None or cost<=quota['budget']-quota['spent'])

    def heartbeat(self,l,ttl=30):
        number(ttl,1,3600)
        with self.engine.begin() as db:
            self._legacy_guard(db,l.tenant)
            _,_,now=self._active(db,l)
            db.execute(update(task).where(task_scope(l.tenant,l.mission,l.task)).values(expiry=now+timedelta(seconds=ttl)))

    def complete(self,l,step,cost,final=False,*,yield_after=False):
        """Atomic LOCAL checkpoint+accounting+outbox; no provider cost reservation."""
        number(step,1); number(cost)
        if type(final) is not bool or type(yield_after) is not bool or (final and yield_after): raise ValueError('INVALID_FINAL')
        t,m,tid=l.tenant,l.mission,l.task
        ident(t,m,tid,l.owner); number(l.fence,1)
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            self._mission(db,t,m)
            old=db.execute(select(receipt).where(scope(receipt,t,m),receipt.c.task==tid,receipt.c.step==step)).mappings().one_or_none()
            if old:
                if (old['cost'],old['final'],old['yield_after'])!=(cost,int(final),int(yield_after)): raise ValueError('IDEMPOTENCY_CONFLICT')
                if (old['owner'],old['fence'])!=(l.owner,l.fence): raise ValueError('USE_AUTHORIZED_READ_RECEIPT')
                return old['receipt_id']
            r,q,now=self._active(db,l)
            if step!=q['checkpoint']+1: raise ValueError('CHECKPOINT_MISMATCH_USE_READ_RECEIPT')
            tenant_row=self._tenant(db,t) if self.enforce_tenant_budget else None
            tenant_exceeded=tenant_row is not None and cost>tenant_row['budget']-tenant_row['spent']
            if tenant_exceeded or cost>r['budget']-r['spent']:
                db.execute(update(mission).where(scope(mission,t,m)).values(state='approval_required'))
                db.execute(update(task).where(scope(task,t,m),task.c.state=='running').values(state='queued',owner=None,expiry=None,ready=now,attempts=task.c.attempts-1))
                self._event(db,t,m,'ApprovalRequested',{'task':tid,'reason':'TENANT_BUDGET_EXCEEDED' if tenant_exceeded else 'MISSION_BUDGET_EXCEEDED'})
                return None
            rid=f'{step}:{l.fence}' # scoped by tenant/mission/task in receipt contract
            db.execute(insert(receipt).values(tenant=t,mission=m,task=tid,step=step,cost=cost,final=int(final),yield_after=int(yield_after),fence=l.fence,owner=l.owner,receipt_id=rid))
            db.execute(update(mission).where(scope(mission,t,m)).values(spent=r['spent']+cost))
            if tenant_row is not None:
                db.execute(update(tenant_budget).where(tenant_budget.c.tenant==t).values(spent=tenant_row['spent']+cost))
            values={'checkpoint':step}
            if final: values.update(state='done',owner=None,expiry=None)
            elif yield_after: values.update(state='queued',owner=None,expiry=None,ready=now,attempts=0)
            db.execute(update(task).where(task_scope(t,m,tid)).values(**values))
            self._event(db,t,m,'WorkCompleted' if final else 'CheckpointCommitted',{'task':tid,'step':step,'receipt_id':rid,'cost':cost})
            return rid

    def read_receipt(self,t,m,tid,step):
        """Trusted authorized reader; never grants ability to replay a side effect."""
        ident(t,m,tid); number(step,1)
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            r=db.execute(select(receipt).where(scope(receipt,t,m),receipt.c.task==tid,receipt.c.step==step)).mappings().one_or_none()
            return dict(r) if r else None

    def fail(self,l,reason,delay=1):
        if reason not in {'TRANSIENT','PERMANENT','TIMEOUT'}: raise ValueError('INVALID_REASON')
        number(delay,0,3600)
        with self.engine.begin() as db:
            self._legacy_guard(db,l.tenant)
            _,q,now=self._active(db,l)
            retry=reason!='PERMANENT' and q['attempts']<q['max_attempts']
            db.execute(update(task).where(task_scope(l.tenant,l.mission,l.task)).values(state='queued' if retry else 'failed',owner=None,expiry=None,ready=now+timedelta(seconds=delay)))
            self._event(db,l.tenant,l.mission,'WorkFailed',{'task':l.task,'reason':reason,'retry':retry})

    def revoke(self,t,m):
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            r=self._mission(db,t,m)
            if r['state']=='revoked': return
            db.execute(update(mission).where(scope(mission,t,m)).values(state='revoked'))
            db.execute(update(task).where(scope(task,t,m),task.c.state.in_(['running','queued'])).values(state='revoked',owner=None,expiry=None))
            self._event(db,t,m,'MissionRevoked',{})

    def events(self,t,m,after=0):
        ident(t,m); number(after)
        with self.engine.begin() as db:
            self._legacy_guard(db,t)
            return [dict(r) for r in db.execute(select(outbox).where(scope(outbox,t,m),outbox.c.seq>after).order_by(outbox.c.seq).limit(100)).mappings()]

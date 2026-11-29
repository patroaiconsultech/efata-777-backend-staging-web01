"""EFATA-DG08 R05: DG07 R04 advisory read, including held reservations.
No DML, worker, lease or billing. Not an atomic reservation or runtime adapter.
"""
from datetime import timedelta
from hashlib import sha256
import json
from sqlalchemy import select, and_, func
from pg_queue import tenant_budget, mission, task
from worker_r04 import SyntheticStore, control, plan, reservation
from orkio_v2.services.dg08_marketplace_quota import QuotaSnapshot

class R04QuotaReader:
    def __init__(self, store):
        if not isinstance(store,SyntheticStore): raise TypeError('R04 store required')
        self.store=store

    def __call__(self,b,now):
        if self.store._q.enforce_tenant_budget is not True:return None
        held=reservation.c.state=='held'
        tenant_held=select(func.coalesce(func.sum(reservation.c.amount),0)).where(reservation.c.tenant==b.tenant_id,held).scalar_subquery()
        mission_held=select(func.coalesce(func.sum(reservation.c.amount),0)).where(reservation.c.tenant==b.tenant_id,reservation.c.mission==b.mission_id,held).scalar_subquery()
        j=tenant_budget.join(mission,tenant_budget.c.tenant==mission.c.tenant).join(task,and_(mission.c.tenant==task.c.tenant,mission.c.mission==task.c.mission)).join(control,control.c.tenant==task.c.tenant).join(plan,and_(plan.c.tenant==task.c.tenant,plan.c.mission==task.c.mission,plan.c.task==task.c.task))
        s=select(tenant_budget.c.budget.label('tb'),tenant_budget.c.spent.label('ts'),mission.c.budget.label('mb'),mission.c.spent.label('ms'),mission.c.state.label('mst'),task.c.state.label('tst'),control.c.killed,tenant_held.label('th'),mission_held.label('mh')).select_from(j).where(tenant_budget.c.tenant==b.tenant_id,mission.c.mission==b.mission_id,task.c.task==b.task_id)
        with self.store.engine.connect() as conn:
            row=conn.execute(s).mappings().one_or_none()
        if not row or row['killed'] is not False or row['mst']!='active' or row['tst'] not in ('queued','running'):return None
        if any(type(row[k]) is not int or row[k]<0 for k in ('tb','ts','mb','ms','th','mh')):return None
        remaining=min(row['tb']-row['ts']-row['th'],row['mb']-row['ms']-row['mh'])
        if remaining<0:return None
        ref=sha256(json.dumps([b.tenant_id,b.mission_id,b.task_id,b.correlation_id,dict(row),now.isoformat()],sort_keys=True).encode()).hexdigest()
        return QuotaSnapshot(b,'advisory:'+ref,remaining,now,now+timedelta(seconds=10))

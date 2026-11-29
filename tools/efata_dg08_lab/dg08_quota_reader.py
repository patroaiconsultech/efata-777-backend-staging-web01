"""EFATA-DG08 lab adapter against pinned DG07 tables. Read-only; no lease,
reservation, receipt, outbox, provider or billing. Not runtime wired.
"""
from datetime import timedelta
from hashlib import sha256
import json
from sqlalchemy import select, and_
from pg_queue import Queue, tenant_budget, mission, task
from orkio_v2.services.dg08_marketplace_quota import QuotaSnapshot

class QuotaReader:
    def __init__(self,queue: Queue): self.queue=queue
    def __call__(self,b,now):
        if self.queue.enforce_tenant_budget is not True: return None
        # One statement, scoped on all IDs. Actual DG07 complete() rechecks
        # budgets under row locks; this advisory read makes no reservation.
        j=tenant_budget.join(mission,tenant_budget.c.tenant==mission.c.tenant).join(task,and_(mission.c.tenant==task.c.tenant,mission.c.mission==task.c.mission))
        s=select(tenant_budget.c.budget.label('tb'),tenant_budget.c.spent.label('ts'),mission.c.budget.label('mb'),mission.c.spent.label('ms'),mission.c.state.label('mst'),task.c.state.label('tst')).select_from(j).where(tenant_budget.c.tenant==b.tenant_id,mission.c.mission==b.mission_id,task.c.task==b.task_id)
        with self.queue.engine.connect() as conn:
            row=conn.execute(s).mappings().one_or_none()
        if not row or row['mst']!='active' or row['tst'] not in ('queued','running'): return None
        remaining=min(row['tb']-row['ts'],row['mb']-row['ms'])
        if remaining<0:return None
        ref=sha256(json.dumps([b.tenant_id,b.mission_id,b.task_id,b.correlation_id,dict(row),now.isoformat()],sort_keys=True).encode()).hexdigest()
        return QuotaSnapshot(b,'advisory:'+ref,remaining,now,now+timedelta(seconds=10))

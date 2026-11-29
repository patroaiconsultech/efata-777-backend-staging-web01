"""EFATA-DG07 C01: local SQLite queue proof, no external side effects.
Internal lab API only; caller authentication and production DB are not implemented.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import sqlite3
import time


@dataclass(frozen=True)
class Lease:
    tenant: str
    task: str
    fence: int
    checkpoint: int


class Queue:
    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        with self.tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS tasks (
                tenant TEXT NOT NULL, task TEXT NOT NULL, budget INTEGER NOT NULL,
                spent INTEGER NOT NULL DEFAULT 0, checkpoint INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL DEFAULT 'queued', fence INTEGER NOT NULL DEFAULT 0,
                expiry REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                ready REAL NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
                PRIMARY KEY(tenant,task))''')
            db.execute('''CREATE TABLE IF NOT EXISTS receipts (
                tenant TEXT NOT NULL, task TEXT NOT NULL, step INTEGER NOT NULL,
                cost INTEGER NOT NULL, final INTEGER NOT NULL,
                PRIMARY KEY(tenant,task,step))''')

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def submit(self, tenant, task, budget, max_attempts=3):
        if not tenant or not task or type(budget) is not int or budget < 0 or type(max_attempts) is not int or not 1 <= max_attempts <= 100:
            raise ValueError('INVALID_TASK')
        with self.tx() as db:
            db.execute('INSERT OR IGNORE INTO tasks(tenant,task,budget,max_attempts) VALUES(?,?,?,?)', (tenant,task,budget,max_attempts))
            r = self._get(db,tenant,task)
            if (r['budget'],r['max_attempts']) != (budget,max_attempts):
                raise ValueError('IDEMPOTENCY_CONFLICT')

    @staticmethod
    def _get(db,tenant,task):
        r = db.execute('SELECT * FROM tasks WHERE tenant=? AND task=?',(tenant,task)).fetchone()
        if r is None:
            raise KeyError('TASK_NOT_FOUND')
        return r

    def state(self,tenant,task):
        with self.tx() as db:
            return dict(self._get(db,tenant,task))

    def claim(self,tenant,ttl=30):
        if type(ttl) is not int or not 1 <= ttl <= 3600:
            raise ValueError('INVALID_TTL')
        with self.tx() as db:
            now = self.clock()
            db.execute("UPDATE tasks SET state='failed' WHERE tenant=? AND state='running' AND expiry<=? AND attempts>=max_attempts",(tenant,now))
            r = db.execute("""SELECT * FROM tasks WHERE tenant=? AND attempts<max_attempts AND
                ((state='queued' AND ready<=?) OR (state='running' AND expiry<=?)) ORDER BY ready,task LIMIT 1""",(tenant,now,now)).fetchone()
            if r is None:
                return None
            fence = r['fence']+1
            db.execute("UPDATE tasks SET state='running',fence=?,expiry=?,attempts=attempts+1 WHERE tenant=? AND task=?",(fence,now+ttl,tenant,r['task']))
            return Lease(tenant,r['task'],fence,r['checkpoint'])

    def _active(self,r,lease):
        if r['state']!='running' or r['fence']!=lease.fence or r['expiry']<=self.clock():
            raise ValueError('STALE_OR_INACTIVE_LEASE')

    def complete_step(self,lease,step,cost,final=False):
        """Atomic local receipt + accounting + checkpoint; never calls a provider."""
        if type(cost) is not int or cost<0 or type(step) is not int or step<1 or type(final) is not bool:
            raise ValueError('INVALID_STEP')
        with self.tx() as db:
            r = self._get(db,lease.tenant,lease.task)
            old = db.execute('SELECT step,cost,final FROM receipts WHERE tenant=? AND task=? AND step=?',(lease.tenant,lease.task,step)).fetchone()
            if old:
                if (old['cost'],old['final']) != (cost,int(final)):
                    raise ValueError('IDEMPOTENCY_CONFLICT')
                return 'already_committed'
            self._active(r,lease)
            if step!=r['checkpoint']+1:
                raise ValueError('CHECKPOINT_MISMATCH')
            if cost>r['budget']-r['spent']:
                db.execute("UPDATE tasks SET state='budget_blocked' WHERE tenant=? AND task=?",(lease.tenant,lease.task))
                return 'budget_blocked'
            db.execute('INSERT INTO receipts VALUES(?,?,?,?,?)',(lease.tenant,lease.task,step,cost,int(final)))
            db.execute('UPDATE tasks SET spent=spent+?,checkpoint=?,state=? WHERE tenant=? AND task=?',(cost,step,'completed' if final else 'running',lease.tenant,lease.task))
            return 'committed'

    def fail(self,lease):
        with self.tx() as db:
            r=self._get(db,lease.tenant,lease.task)
            self._active(r,lease)
            state='failed' if r['attempts']>=r['max_attempts'] else 'queued'
            db.execute('UPDATE tasks SET state=?,ready=? WHERE tenant=? AND task=?',(state,self.clock()+min(60,2**min(r['attempts'],6)),lease.tenant,lease.task))
            return state

    def cancel(self,tenant,task):
        with self.tx() as db:
            self._get(db,tenant,task)
            db.execute("UPDATE tasks SET state='cancelled',fence=fence+1 WHERE tenant=? AND task=? AND state IN ('queued','running','budget_blocked')",(tenant,task))

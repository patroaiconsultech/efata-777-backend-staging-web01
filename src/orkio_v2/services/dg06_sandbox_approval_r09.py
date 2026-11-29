"""R09 local sandbox-only authority. No route registration or execution.
Trusted composition resolves current turn, source/PRD bytes and fence independently
of the client. Native sessions and segregated MFA approval are mandatory. SQLite
serializes consumption, not IAM/mission/worker databases; recheck at boundaries.
"""
from dataclasses import dataclass, asdict, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3
from contextlib import closing
from uuid import uuid4

from ..runtime.contracts import CanonicalTurnContext
from ..runtime.mission_store_lab import (MissionStore, WorkItem, MissionTaskV1,
    VerifiedDispatchApproval, canonical)
from .dg06_approval_lab import ID, DIGEST
from .dg06_verified_approval_r06 import NativeApprovalLedger
from .thread_access_policy import require_thread_access, require_message_read
from .thread_agent_grants import require_agents_allowed

CAPABILITY = 'dg03.task_app.v1'
POLICY = 'dg06.sandbox.approval.v1'
DENIED = 'SANDBOX_AUTHORIZATION_DENIED'
MAX_TTL = timedelta(minutes=5)

@dataclass(frozen=True)
class SandboxScope:
    """Server-resolved pins, not a DTO accepted from HTTP or model output."""
    turn: CanonicalTurnContext
    prd_sha256: str
    source_sha256: str
    fence: int
    prd_bytes: bytes
    source_manifest_bytes: bytes
    environment: str = 'LAB_ONLY'
    output_scope: str = 'disposable-task-app'

@dataclass(frozen=True)
class SandboxClaim:
    approval_id: str
    intent_sha256: str
    task_id: str
    tenant_id: str
    fence: int
    claim_id: str
    schema: str = 'SandboxClaim.v1'

class SandboxApproval:
    def __init__(self, *, native, missions, scope_for, lab_only=False):
        if (lab_only is not True or type(native) is not NativeApprovalLedger or
            type(missions) is not MissionStore or not callable(scope_for)):
            raise PermissionError(DENIED)
        self.native, self.missions, self.scope_for = native, missions, scope_for
        with native._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS sandbox_approval_r09 (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL, tenant TEXT NOT NULL,
                mission TEXT NOT NULL, task TEXT NOT NULL, requester TEXT NOT NULL,
                requester_subject TEXT NOT NULL, requester_session TEXT NOT NULL,
                approver TEXT, approver_subject TEXT, approver_session TEXT,
                expires REAL NOT NULL, state TEXT NOT NULL CHECK(state IN ('REQUESTED','APPROVED','REVOKED')),
                UNIQUE(id,digest))''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS sandbox_r09_live ON sandbox_approval_r09(tenant,mission,task) WHERE state != 'REVOKED'")
            db.execute('''CREATE TABLE IF NOT EXISTS sandbox_claim_r09 (
                approval_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, mission TEXT NOT NULL,
                task TEXT NOT NULL, digest TEXT NOT NULL, fence INTEGER NOT NULL,
                claim_id TEXT NOT NULL UNIQUE, UNIQUE(tenant,mission,task))''')

    def _persisted(self, item, approval_id=None):
        # Read-only connection; no writes or migrations to DG02's schema. The
        # dispatch consumer is already inside DG02's write transaction, so do not
        # re-enter MissionStore._transaction. Uncommitted receipts are not used.
        uri = Path(self.missions.path).resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            m = db.execute('SELECT scope,proposal,cancelled FROM mission WHERE id=?', (item.mission.mission_id,)).fetchone()
            if not m or m['cancelled']: raise PermissionError(DENIED)
            scope = asdict(item.mission); del scope['mission_id']
            if m['scope'] != canonical(scope): raise PermissionError(DENIED)
            actual = [x for x in MissionStore._items(db,item.mission,m['proposal']) if x.task.task_id == item.task.task_id]
            if actual != [replace(item,state='awaiting_approval')]: raise PermissionError(DENIED)
            if approval_id is not None:
                row = db.execute('SELECT approval_id,payload_sha256 FROM dispatch_receipt WHERE task_id=?',(item.task.task_id,)).fetchone()
                if not row or tuple(row) != (approval_id,item.payload_sha256): raise PermissionError(DENIED)

    def _scope(self, item):
        if type(item) is not WorkItem or item.task.capability != CAPABILITY or item.state not in ('awaiting_approval','dispatch_ready'):
            raise PermissionError(DENIED)
        m,t = item.mission,item.task
        if not all(type(x) is str and ID.fullmatch(x) for x in (*asdict(m).values(),*asdict(t).values())):
            raise PermissionError(DENIED)
        s = self.scope_for(item)
        if type(s) is not SandboxScope or type(s.turn) is not CanonicalTurnContext: raise PermissionError(DENIED)
        c = s.turn
        if ((c.tenant_id,c.user_id,c.thread_id,c.execution_id,c.request_id,c.turn_owner_agent_id)
            != (m.tenant_id,m.user_id,m.thread_id,m.execution_id,m.correlation_id,m.owner_agent_id)
            or c.governance_mode != 'lab' or c.ownership_locked is not True
            or c.internal_persistence_allowed is not True or c.execution_allowed is not True
            or c.external_write_allowed is not False or s.environment != 'LAB_ONLY'
            or s.output_scope != 'disposable-task-app' or type(s.fence) is not int or not 0<s.fence<2**63
            or not all(type(v) is str and DIGEST.fullmatch(v) for v in (s.prd_sha256,s.source_sha256,item.payload_sha256))
            or type(s.prd_bytes) is not bytes or not 0<len(s.prd_bytes)<=16000
            or type(s.source_manifest_bytes) is not bytes or not 0<len(s.source_manifest_bytes)<=2_000_000
            or sha256(s.prd_bytes).hexdigest()!=s.prd_sha256
            or sha256(s.source_manifest_bytes).hexdigest()!=s.source_sha256):
            raise PermissionError(DENIED)
        self._persisted(item)
        return s,sha256(canonical([POLICY,asdict(m),asdict(t),item.payload_sha256,s.prd_sha256,s.source_sha256,s.fence,s.environment,s.output_scope]).encode()).hexdigest()

    def _requester(self,item,*,session_id=None,token=None):
        p,sid = self.native._native(**({'session_id':session_id} if session_id is not None else {'token':token}))
        m=item.mission
        if (p.tenant_id,p.user_id)!=(m.tenant_id,m.user_id):raise PermissionError(DENIED)
        with self.native.sessions() as db:
            self.native._roles(db,p)
            member=require_thread_access(db,thread_id=m.thread_id,tenant_id=m.tenant_id,user_id=m.user_id,require_write=True).participant
            require_message_read(member)
            require_agents_allowed(member,[m.owner_agent_id,item.task.agent_id],is_admin=False)
        return p,sid

    def describe(self,item,*,requester_token):
        self._requester(item,token=requester_token)
        _,digest=self._scope(item)
        return digest

    def request(self,item,*,requester_token,ttl=MAX_TTL):
        if not isinstance(ttl,timedelta) or not timedelta(0)<ttl<=MAX_TTL:raise PermissionError(DENIED)
        try:
            with self.native._tx() as db:
                _,digest=self._scope(item); p,sid=self._requester(item,token=requester_token); rid=uuid4().hex; m=item.mission
                if db.execute('SELECT 1 FROM sandbox_claim_r09 WHERE tenant=? AND mission=? AND task=?',(m.tenant_id,m.mission_id,item.task.task_id)).fetchone():raise PermissionError(DENIED)
                db.execute('INSERT INTO sandbox_approval_r09(id,digest,tenant,mission,task,requester,requester_subject,requester_session,expires,state) VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (rid,digest,m.tenant_id,m.mission_id,item.task.task_id,p.user_id,p.external_subject,sid,(self.native._now()+ttl).timestamp(),'REQUESTED'))
                self.native._event(db,rid,digest,p,'SANDBOX_REQUESTED')
                return rid
        except Exception: raise PermissionError(DENIED) from None

    def preview(self,item,approval_id,*,approver_token):
        """Human-readable authorization metadata; no content, tokens or execution."""
        try:
            with self.native._tx() as db:
                scope,digest=self._scope(item)
                r=db.execute('SELECT * FROM sandbox_approval_r09 WHERE id=? AND digest=?',(approval_id,digest)).fetchone()
                if not r or r['state']!='REQUESTED' or r['expires']<=self.native._now().timestamp():raise PermissionError(DENIED)
                p,sid=self._requester(item,session_id=r['requester_session'])
                if (p.user_id,p.external_subject,sid)!=(r['requester'],r['requester_subject'],r['requester_session']):raise PermissionError(DENIED)
                human,_=self.native._native(token=approver_token,mfa=True)
                self.native._approver(human,p)
                return dict(approval_id=approval_id,confirmed_digest=digest,tenant_id=item.mission.tenant_id,
                    mission_id=item.mission.mission_id,task_id=item.task.task_id,agent_id=item.task.agent_id,
                    capability=CAPABILITY,environment=scope.environment,output_scope=scope.output_scope,
                    payload_sha256=item.payload_sha256,prd_sha256=scope.prd_sha256,source_sha256=scope.source_sha256,
                    fence=scope.fence,expires_at=datetime.fromtimestamp(r['expires'],timezone.utc).isoformat(),
                    constraints=['local disposable sandbox','synthetic data','no external writes or providers','single-use claim'])
        except Exception:raise PermissionError(DENIED) from None

    def approve(self,item,approval_id,*,confirmed_digest,approver_token):
        """Call only from explicit authenticated human confirmation handler (not Jarvis/model)."""
        try:
            with self.native._tx() as db:
                _,digest=self._scope(item)
                r=db.execute('SELECT * FROM sandbox_approval_r09 WHERE id=? AND digest=?',(approval_id,digest)).fetchone()
                if not r or confirmed_digest!=digest or r['state']!='REQUESTED' or r['expires']<=self.native._now().timestamp():raise PermissionError(DENIED)
                p,sid=self._requester(item,session_id=r['requester_session'])
                if (p.user_id,p.external_subject,sid)!=(r['requester'],r['requester_subject'],r['requester_session']):raise PermissionError(DENIED)
                human,hs=self.native._native(token=approver_token,mfa=True)
                self.native._approver(human,p)
                db.execute("UPDATE sandbox_approval_r09 SET state='APPROVED',approver=?,approver_subject=?,approver_session=? WHERE id=?",(human.user_id,human.external_subject,hs,approval_id))
                self.native._event(db,approval_id,digest,human,'SANDBOX_APPROVED')
        except Exception:raise PermissionError(DENIED) from None

    def revoke(self,approval_id,*,approver_token):
        from ..auth import Principal
        try:
            with self.native._tx() as db:
                r=db.execute('SELECT * FROM sandbox_approval_r09 WHERE id=?',(approval_id,)).fetchone()
                if not r:raise PermissionError(DENIED)
                human,_=self.native._native(token=approver_token,mfa=True)
                self.native._approver(human,Principal(r['requester'],r['tenant'],(),external_subject=r['requester_subject']))
                if r['state']!='REVOKED':
                    db.execute("UPDATE sandbox_approval_r09 SET state='REVOKED' WHERE id=?",(approval_id,))
                    self.native._event(db,approval_id,r['digest'],human,'SANDBOX_REVOKED')
        except Exception:raise PermissionError(DENIED) from None

    def _current(self,db,item,*,approval_id=None):
        s,digest=self._scope(item);m=item.mission
        r=db.execute("SELECT * FROM sandbox_approval_r09 WHERE tenant=? AND mission=? AND task=? AND digest=? AND state='APPROVED'",(m.tenant_id,m.mission_id,item.task.task_id,digest)).fetchone()
        if not r or (approval_id is not None and r['id']!=approval_id) or r['expires']<=self.native._now().timestamp():raise PermissionError(DENIED)
        p,sid=self._requester(item,session_id=r['requester_session'])
        h,_=self.native._native(session_id=r['approver_session'],mfa=True)
        if (p.user_id,p.external_subject,sid)!=(r['requester'],r['requester_subject'],r['requester_session']) or (h.user_id,h.external_subject)!=(r['approver'],r['approver_subject']):raise PermissionError(DENIED)
        self.native._approver(h,p)
        return r,s,digest,p

    def verified_approval(self,item):
        """DG02 live projection only. A positive receipt cannot replace claim."""
        try:
            with self.native._tx() as db:
                r,_,_,_=self._current(db,item)
                if db.execute('SELECT 1 FROM sandbox_claim_r09 WHERE approval_id=?',(r['id'],)).fetchone():return None
                return VerifiedDispatchApproval(r['id'],item.payload_sha256,r['approver'],datetime.fromtimestamp(r['expires'],timezone.utc),True)
        except Exception:return None

    def claim(self,task,*,fence):
        """DG07 must call at claim, before the generator. No retries after consumption."""
        try:
            if type(task) is not MissionTaskV1 or task.schema!='MissionTask.v1' or task.state!='dispatch_ready' or task.item.state!='dispatch_ready':raise PermissionError(DENIED)
            with self.native._tx() as db:
                r,s,d,p=self._current(db,task.item,approval_id=task.approval_id)
                if type(fence) is not int or fence!=s.fence:raise PermissionError(DENIED)
                self._persisted(task.item,r['id']);m=task.item.mission; cid=uuid4().hex
                db.execute('INSERT INTO sandbox_claim_r09 VALUES(?,?,?,?,?,?,?)',(r['id'],m.tenant_id,m.mission_id,task.item.task.task_id,d,fence,cid))
                self.native._event(db,r['id'],d,p,'SANDBOX_CLAIMED')
                return SandboxClaim(r['id'],d,task.item.task.task_id,m.tenant_id,fence,cid)
        except Exception:raise PermissionError(DENIED) from None

    def verify_claim(self,task,claim,*,fence):
        """Revalidate at generator boundaries and before publishing. No continuous revocation guarantee."""
        try:
            if (type(task) is not MissionTaskV1 or type(claim) is not SandboxClaim or task.schema!='MissionTask.v1' or task.state!='dispatch_ready' or task.item.state!='dispatch_ready'):return False
            with self.native._tx() as db:
                r,s,d,_=self._current(db,task.item,approval_id=task.approval_id)
                self._persisted(task.item,r['id']);m=task.item.mission
                row=db.execute('SELECT * FROM sandbox_claim_r09 WHERE approval_id=?',(r['id'],)).fetchone()
                return bool(row and type(fence) is int and fence==s.fence and claim==SandboxClaim(r['id'],d,task.item.task.task_id,m.tenant_id,fence,row['claim_id']))
        except Exception:return False


def lab_approval_router(gate, *, resolve_item):
    """Opt-in local ASGI composition, never mounted by default.
    resolve_item is trusted server code; only identifiers and a confirmation
    digest arrive from the client. Bearer must be a real native session token.
    No approval from Jarvis transcript, UI flags or arbitrary headers.
    """
    from fastapi import APIRouter, Request, HTTPException
    from pydantic import BaseModel, ConfigDict, Field

    if type(gate) is not SandboxApproval or not callable(resolve_item):raise PermissionError(DENIED)
    router=APIRouter(prefix='/lab/dg06/sandbox/v1')

    class Confirmation(BaseModel):
        model_config=ConfigDict(extra='forbid',strict=True)
        approval_id: str=Field(pattern=r'^[a-f0-9]{32}$')
        confirmed_digest: str=Field(pattern=r'^[a-f0-9]{64}$')

    def token(req):
        parts=req.headers.get('Authorization','').split(' ')
        if len(parts)!=2 or parts[0].lower()!='bearer' or not parts[1]:raise PermissionError(DENIED)
        return parts[1]

    def item_for(tenant,mission,task):
        if not all(ID.fullmatch(v) for v in (tenant,mission,task)):raise PermissionError(DENIED)
        item=resolve_item(tenant,mission,task)
        if type(item) is not WorkItem or (item.mission.tenant_id,item.mission.mission_id,item.task.task_id)!=(tenant,mission,task):raise PermissionError(DENIED)
        return item

    @router.post('/{tenant}/{mission}/{task}/request')
    async def request(tenant: str,mission: str,task: str,req: Request):
        try:
            bearer=token(req); item=item_for(tenant,mission,task)
            rid=gate.request(item,requester_token=bearer)
            digest=gate.describe(item,requester_token=bearer)
            return {'approval_id':rid,'confirmed_digest':digest,'state':'REQUESTED','capability':CAPABILITY,'environment':'LAB_ONLY'}
        except Exception:raise HTTPException(status_code=403,detail=DENIED) from None

    @router.get('/{tenant}/{mission}/{task}/review/{approval_id}')
    async def review(tenant: str,mission: str,task: str,approval_id: str,req: Request):
        try:
            bearer=token(req);item=item_for(tenant,mission,task)
            return gate.preview(item,approval_id,approver_token=bearer)
        except Exception:raise HTTPException(status_code=403,detail=DENIED) from None

    @router.post('/{tenant}/{mission}/{task}/confirm')
    async def confirm(tenant: str,mission: str,task: str,body: Confirmation,req: Request):
        try:
            bearer=token(req);item=item_for(tenant,mission,task)
            gate.approve(item,body.approval_id,confirmed_digest=body.confirmed_digest,approver_token=bearer)
            return {'approval_id':body.approval_id,'state':'APPROVED','capability':CAPABILITY,'environment':'LAB_ONLY'}
        except Exception:raise HTTPException(status_code=403,detail=DENIED) from None

    return router

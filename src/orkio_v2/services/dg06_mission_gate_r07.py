"""DG06 R07 V2: isolated HTTP/consumer admission gate. No executor, no route registration.
Only catalog.read is currently supported; a receipt is NOT a worker lease.
Trusted composition supplies the existing mission store and exact intent resolver.
"""
from dataclasses import dataclass, asdict
from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from .dg06_verified_approval_r06 import NativeApprovalLedger
from .dg06_document_grant_r06 import DocumentGrantLedger
from .dg06_approval_lab import Intent, fingerprint, ID
from ..runtime.mission_store_lab import MissionStore, WorkItem

DENIED = 'AUTHORIZATION_DENIED'

@dataclass(frozen=True)
class AdmissionReceipt:
    approval_id: str
    tenant_id: str
    mission_id: str
    task_id: str
    payload_sha256: str
    fence: int
    schema: str = 'VerifiedApproval.v1-lab-admission'
    admitted: bool = True
    execution_allowed: bool = False

class ApprovalReference(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    approval_id: str = Field(pattern=r'^[0-9a-f]{32}$')

class MissionGate:
    def __init__(self, *, ledger, store, intent_for, cookie_name):
        if type(ledger) is not NativeApprovalLedger or type(store) is not MissionStore or not callable(intent_for) or not cookie_name:
            raise PermissionError(DENIED)
        self.ledger, self.store, self.intent_for, self.cookie_name = ledger, store, intent_for, cookie_name
        self.documents = DocumentGrantLedger(ledger)
        with ledger._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS mission_gate_use_r07 (
                approval_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, mission TEXT NOT NULL,
                task TEXT NOT NULL, digest TEXT NOT NULL,
                UNIQUE(tenant,mission,task))''')

    def _principal(self, request, tenant):
        p, sid = self.ledger._native(token=request.cookies.get(self.cookie_name))
        if p.tenant_id != tenant:
            raise PermissionError(DENIED)
        with self.ledger.sessions() as db:
            self.ledger._roles(db,p)
        return p,sid

    def _item(self, request, journey, task, p):
        items = self.store.pending(request, journey)
        matches = [i for i in items if type(i) is WorkItem and i.task.task_id == task]
        if len(matches)!=1: raise PermissionError(DENIED)
        i=matches[0]
        if (i.state!='awaiting_approval' or (i.mission.tenant_id,i.mission.user_id)!=(p.tenant_id,p.user_id)
                or i.task.capability!='catalog.read'):
            raise PermissionError(DENIED)
        return i

    def consume(self, request, *, tenant, journey, task, approval_id):
        """One local admission per task. All invalid cases return uniform denial.
        No distributed atomicity: DG07 must revalidate at claim; no execution grant.
        """
        try:
            if not all(type(x) is str and ID.fullmatch(x) for x in (tenant,journey,task,approval_id)):
                raise PermissionError(DENIED)
            p,sid=self._principal(request,tenant)
            item=self._item(request,journey,task,p)
            intent=self.intent_for(item)
            if type(intent) is not Intent or intent.kind!='execution': raise PermissionError(DENIED)
            b,m,t=intent.binding,item.mission,item.task
            if ((b.tenant_id,b.user_id,b.thread_id,b.execution_id,b.correlation_id,b.mission_id,b.task_id,b.agent_id)
                !=(m.tenant_id,m.user_id,m.thread_id,m.execution_id,m.correlation_id,m.mission_id,t.task_id,t.agent_id)
                or b.candidate.plugin_id!=t.capability or intent.payload_sha256!=item.payload_sha256):
                raise PermissionError(DENIED)
            digest=fingerprint(intent)
            with self.ledger._tx() as db:
                current=self.ledger._current(db,intent)
                if current is None: raise PermissionError(DENIED)
                row,_=current
                proof=db.execute('SELECT requester_session FROM native_proof WHERE approval_id=?',(row['id'],)).fetchone()
                if row['id']!=approval_id or row['digest']!=digest or not proof or proof['requester_session']!=sid:
                    raise PermissionError(DENIED)
                # Re-read mission and native session before recording the single-use receipt.
                if self._item(request,journey,task,p)!=item or self._principal(request,tenant)!=(p,sid):
                    raise PermissionError(DENIED)
                db.execute('INSERT INTO mission_gate_use_r07 VALUES (?,?,?,?,?)',(approval_id,tenant,m.mission_id,t.task_id,digest))
                self.ledger._event(db,approval_id,digest,p,'LAB_ADMITTED_ONCE')
            return AdmissionReceipt(approval_id,tenant,m.mission_id,t.task_id,item.payload_sha256,intent.fence)
        except Exception:
            raise PermissionError(DENIED) from None

    def authorize_document(self, request, *, tenant, document_id):
        """Evaluate native identity + existing grant contract, but never permit content.
        This gate does not replace public/internal routes or reveal document existence.
        """
        try:
            p,sid=self._principal(request,tenant)
            a=self.ledger.assignment()
            if not self.ledger._same(a.principal,p): raise PermissionError(DENIED)
            who,current_sid=self.ledger._native(token=self.ledger.requester_cookie())
            if not self.ledger._same(who,p) or current_sid!=sid: raise PermissionError(DENIED)
            self.documents.evaluate(document_id)
        except Exception:
            pass
        raise PermissionError(DENIED)


def lab_router(gate: MissionGate):
    """Explicit isolated composition only. Never mount in production automatically."""
    router=APIRouter(prefix='/lab/dg06/v1')
    @router.post('/tenants/{tenant}/journeys/{journey}/tasks/{task}/admit')
    async def admit(tenant: str, journey: str, task: str, body: ApprovalReference, request: Request):
        try: return asdict(gate.consume(request,tenant=tenant,journey=journey,task=task,approval_id=body.approval_id))
        except PermissionError: raise HTTPException(status_code=403,detail=DENIED) from None
    @router.get('/tenants/{tenant}/documents/{document_id}')
    async def document(tenant: str, document_id: str, request: Request):
        try: gate.authorize_document(request,tenant=tenant,document_id=document_id)
        except PermissionError: raise HTTPException(status_code=403,detail=DENIED) from None
        raise HTTPException(status_code=403,detail=DENIED)
    return router

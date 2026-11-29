"""DG06 R08 opt-in vertical lab. No production route or factory execution.
DG04 authenticates the bearer; native IAM independently binds the cookie to the
same tenant/user/session. DG02 persists the actual work item; DG06 consumes a
single-use admission; DG07 may settle ONLY an inert zero-cost lab task.
Separate stores cannot provide distributed revocation atomicity. A failed
admission-to-worker handoff remains consumed (manual lab reset, never bypass).
"""
from dataclasses import asdict
from fastapi import HTTPException, Request
from orkio_v2.services.jarvis_http_lab import create_jarvis_lab_api, JarvisHandoffLab
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.dg06_mission_gate_r07 import MissionGate, ApprovalReference, DENIED
from orkio_v2.services.dg06_verified_approval_r06 import NativeApprovalLedger
from orkio_v2.services.dg06_approval_lab import Intent, ExecutionApproval, fingerprint
from orkio_v2.runtime.mission_store_lab import MissionStore
from authorized_worker_r07 import AuthorizedWorker, LabCompletion
from worker_r04 import SyntheticStore


def create_authorized_jarvis_lab(*, gateway, sessions, missions, approvals,
                                  queue, intent_for, cookie_name, lab_only=False):
    if (lab_only is not True or type(gateway) is not JarvisGatewayLab or
            type(missions) is not MissionStore or missions.gateway is not gateway or
            type(approvals) is not NativeApprovalLedger or type(queue) is not SyntheticStore or
            queue.engine.dialect.name != 'sqlite' or not callable(intent_for) or not cookie_name):
        raise PermissionError(DENIED)
    app = create_jarvis_lab_api(gateway=gateway, sessions=sessions, lab_only=True)
    handoff = JarvisHandoffLab(gateway)
    # Initialize the admission ledger once; each call binds one immutable intent.
    gate = MissionGate(ledger=approvals, store=missions, intent_for=intent_for, cookie_name=cookie_name)

    def principal(request, journey):
        parts = request.headers.get('authorization', '').split(' ')
        if len(request.headers.getlist('authorization')) != 1 or len(parts) != 2 or parts[0].lower() != 'bearer' or not parts[1]:
            raise PermissionError(DENIED)
        actor = gateway._actor(request)
        p, sid = gate._principal(request, actor.tenant_id)
        if (actor.tenant_id, actor.user_id, actor.session_id) != (p.tenant_id, p.user_id, sid):
            raise PermissionError(DENIED)
        offer = handoff.offer(request=request, journey_id=journey)
        m = offer.candidate.mission
        if (m.tenant_id,m.user_id,m.thread_id) != (actor.tenant_id,actor.user_id,actor.thread_id):
            raise PermissionError(DENIED)
        return p, sid, m

    def current(intent, ref):
        approval = approvals.execution_approval(intent)
        if (type(approval) is not ExecutionApproval or approval.approval_id != ref or
                approval.intent_sha256 != fingerprint(intent) or approval.execution_allowed is not False):
            raise PermissionError(DENIED)
        return approval

    @app.post('/lab/jarvis/journeys/{journey}/tasks/{task}/complete-inert')
    def complete_inert(journey: str, task: str, body: ApprovalReference, request: Request):
        try:
            p, sid, mission = principal(request,journey)
            item = gate._item(request,journey,task,p)
            intent = intent_for(item)
            if type(intent) is not Intent or intent.kind != 'execution' or item.task.capability != 'catalog.read':
                raise PermissionError(DENIED)
            # Resolver is pinned for this call, never re-read from the HTTP payload.
            bound = MissionGate(ledger=approvals,store=missions,intent_for=lambda _:intent,cookie_name=cookie_name)
            before = current(intent,body.approval_id)
            receipt = bound.consume(request,tenant=p.tenant_id,journey=journey,task=task,approval_id=body.approval_id)
            if receipt.execution_allowed is not False or receipt.approval_id != body.approval_id or receipt.mission_id != mission.mission_id:
                raise PermissionError(DENIED)
            if principal(request,journey) != (p,sid,mission) or current(intent,receipt.approval_id) != before:
                raise PermissionError(DENIED)
            worker = AuthorizedWorker(missions=missions,approvals=approvals,queue=queue,request=request,journey_id=journey,lab_only=True)
            # No executor/provider is supplied. DG07 independently checks the
            # persisted work item, approval, fence and one-step zero-cost plan.
            lease = worker.claim(intent,'dg06-r08-inert')
            if current(intent,receipt.approval_id) != before: raise PermissionError(DENIED)
            worker.reserve(intent,lease)
            if current(intent,receipt.approval_id) != before: raise PermissionError(DENIED)
            result = worker.complete(intent,lease)
            if (type(result) is not LabCompletion or result.approval_ref != receipt.approval_id or
                    result.execution_allowed is not False or current(intent,receipt.approval_id) != before):
                raise PermissionError(DENIED)
            return asdict(result)
        except Exception:
            raise HTTPException(403,DENIED) from None

    @app.get('/lab/jarvis/journeys/{journey}/documents/{document_id}')
    def document(journey: str, document_id: str, request: Request):
        try:
            p, _, _ = principal(request,journey)
            gate.authorize_document(request,tenant=p.tenant_id,document_id=document_id)
        except Exception:
            pass
        raise HTTPException(403,DENIED)

    return app

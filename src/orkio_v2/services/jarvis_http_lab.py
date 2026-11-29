"""DG04 R06: opt-in isolated ASGI boundary; never mount in production.

Bearer authentication is delegated to a server-owned session port. A proposal
confirmation is independently read by the gateway, never inferred from HTTP.
Handoff is a typed read-only offer of the actual DG02 Mission candidate; it is
not a durable mission, consumer acknowledgement or execution approval.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
from threading import RLock
from sqlite3 import OperationalError

from fastapi import FastAPI, HTTPException, Request, Depends
from pydantic import BaseModel, ConfigDict, Field
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .jarvis_gateway_lab import JarvisGatewayLab, SessionAuthority
from .jarvis_intent_draft import SessionBinding
from .jarvis_mission_bridge_lab import MissionCandidate
from .jarvis_mission_proposal import ProposalRejected
from .jarvis_mission_status_lab import MissionStatusLab, MissionStateUnknown
from ..runtime.mission_store_lab import MissionStore
from .jarvis_execution_observation_lab import ExecutionObservationLab, WorkerReadPorts


@dataclass(frozen=True, slots=True)
class HandoffOffer:
    candidate: MissionCandidate
    journey_id: str
    revision: int
    receipt_id: str

    def public(self):
        c = self.candidate
        return {'schema_version': 'dg04.jarvis-handoff-offer.lab.v1',
                'journey_id': self.journey_id, 'revision': self.revision,
                'candidate_id': c.mission.mission_id,
                'intent_id': c.intent.intent_id, 'request_id': c.mission.correlation_id,
                'receipt_id': self.receipt_id, 'mission_id': None,
                'status': 'candidate_ready', 'execution_allowed': False,
                'durable': False}


class JarvisHandoffLab:
    """Local serialized reads, no side effects on DG02 or DG07."""
    def __init__(self, gateway: JarvisGatewayLab):
        self.gateway = gateway
        self.lock = RLock()

    def offer(self, *, request, journey_id):
        with self.lock:
            before = self.gateway.observe(request=request, journey_id=journey_id)
            c = self.gateway.confirmed_candidate(request=request, journey_id=journey_id)
            after = self.gateway.observe(request=request, journey_id=journey_id)
            if (c is None or before != after or after['phase'] != 'execution_pending'
                    or c.blocked_context.execution_allowed is not False
                    or c.blocked_context.internal_persistence_allowed is not False
                    or c.blocked_context.external_write_allowed is not False
                    or (after['candidate_id'], after['intent_id'], after['request_id']) !=
                    (c.mission.mission_id, c.intent.intent_id, c.mission.correlation_id)):
                raise ProposalRejected('JARVIS_HANDOFF_DENIED')
            # No bearer, transcript, or actor IDs in public response. Digest is
            # correlation evidence, not a signature or authorization credential.
            values = ['dg04.jarvis-handoff-offer.lab.v1', journey_id, after['revision'],
                      c.mission.mission_id, c.intent.intent_id, c.intent.content_digest,
                      c.mission.correlation_id, c.mission.execution_id, c.consent_evidence_id]
            rid = sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()
            return HandoffOffer(c, journey_id, after['revision'], rid)


class StartBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    turn_id: str = Field(min_length=1, max_length=256)


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


def create_jarvis_lab_api(*, gateway: JarvisGatewayLab, sessions: SessionAuthority,
                          lab_only: bool = False,
                          mission_store: MissionStore | None = None,
                          worker_read_ports: WorkerReadPorts | None = None) -> FastAPI:
    if lab_only is not True or gateway._sessions is not sessions:
        raise PermissionError('JARVIS_LAB_ONLY')
    app = FastAPI(title='EFATA-DG04 isolated Jarvis lab', docs_url=None,
                  redoc_url=None, openapi_url=None)
    handoff = JarvisHandoffLab(gateway)
    missions = MissionStatusLab(store=mission_store, handoff=handoff) if mission_store is not None else None

    if worker_read_ports is not None and missions is None:
        raise PermissionError('JARVIS_MISSION_PORT_UNAVAILABLE')
    execution = ExecutionObservationLab(missions, worker_read_ports) if missions is not None else None

    @app.exception_handler(RequestValidationError)
    async def invalid_payload(request, exc):
        # Never echo raw submitted text, identity, or approval fields.
        return JSONResponse({'detail': 'JARVIS_INVALID_PAYLOAD'}, status_code=422)

    def authenticated(request: Request):
        # Reject missing/invalid bearer before endpoint work. The injected port
        # validates the actual credential; headers are not identity themselves.
        value = request.headers.get('authorization', '')
        parts = value.split(' ')
        if len(request.headers.getlist('authorization')) != 1 or len(parts) != 2 or parts[0].lower() != 'bearer' or not parts[1]:
            raise HTTPException(401, 'JARVIS_UNAUTHENTICATED', headers={'WWW-Authenticate': 'Bearer'})
        try:
            actor = sessions.authenticated_binding(request)
        except Exception:
            actor = None
        if not isinstance(actor, SessionBinding):
            raise HTTPException(401, 'JARVIS_UNAUTHENTICATED', headers={'WWW-Authenticate': 'Bearer'})

    def call(fn, **kwargs):
        with handoff.lock:
            try:
                return fn(**kwargs)
            except (ProposalRejected, PermissionError):
                raise HTTPException(403, 'JARVIS_DENIED') from None
            except (MissionStateUnknown, OperationalError, TimeoutError):
                raise HTTPException(503, 'JARVIS_MISSION_STATE_UNKNOWN') from None
            except ValueError:
                raise HTTPException(409, 'JARVIS_MISSION_CONFLICT') from None

    @app.middleware('http')
    async def no_cache(request, call_next):
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/lab/jarvis/journeys', dependencies=[Depends(authenticated)])
    def start(request: Request, body: StartBody):
        return call(gateway.start, request=request, turn_id=body.turn_id)

    @app.get('/lab/jarvis/journeys/{journey_id}', dependencies=[Depends(authenticated)])
    def observe(request: Request, journey_id: str):
        return call(gateway.observe, request=request, journey_id=journey_id)

    @app.post('/lab/jarvis/journeys/{journey_id}/{action}', dependencies=[Depends(authenticated)])
    def transition(request: Request, journey_id: str, action: str, body: EmptyBody):
        if action == 'admit' and missions is not None:
            return call(missions.admit, request=request, journey_id=journey_id)
        if action in ('cancel', 'disconnect') and missions is not None:
            return call(missions.end, request=request, journey_id=journey_id, action=action)
        if action not in ('confirm', 'cancel', 'disconnect'):
            raise HTTPException(404, 'JARVIS_UNKNOWN_ACTION')
        return call(getattr(gateway, action), request=request, journey_id=journey_id)

    @app.get('/lab/jarvis/journeys/{journey_id}/handoff', dependencies=[Depends(authenticated)])
    def read_handoff(request: Request, journey_id: str):
        return call(handoff.offer, request=request, journey_id=journey_id).public()

    @app.get('/lab/jarvis/journeys/{journey_id}/mission', dependencies=[Depends(authenticated)])
    def read_mission(request: Request, journey_id: str):
        if missions is None:
            raise HTTPException(404, 'JARVIS_MISSION_PORT_UNAVAILABLE')
        return call(missions.read, request=request, journey_id=journey_id)

    @app.get('/lab/jarvis/journeys/{journey_id}/execution', dependencies=[Depends(authenticated)])
    def read_execution(request: Request, journey_id: str):
        if execution is None:
            raise HTTPException(404, 'JARVIS_MISSION_PORT_UNAVAILABLE')
        return call(execution.read, request=request, journey_id=journey_id)

    return app

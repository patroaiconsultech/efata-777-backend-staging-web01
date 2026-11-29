"""Actual DG02 and DG07 readers; synthetic authority only, no app execution."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from orkio_v2.runtime.mission_store_lab import MissionAccess, VerifiedDispatchApproval
from orkio_v2.services.jarvis_execution_observation_lab import ExecutionObservationLab, WorkerReadPorts
from orkio_v2.services.jarvis_mission_status_lab import MissionStatusLab, MissionStateUnknown
from orkio_v2.services.jarvis_http_lab import JarvisHandoffLab, create_jarvis_lab_api
from test_jarvis_mission_status_r08 import flow, admit, counts
from test_jarvis_http_lab import start, confirm, path, FRONTEND
from test_jarvis_mission_bridge_lab import B
from test_dg07_authorized_worker_r07_v2 import composed, native, authority, lab, verified


class DispatchFixture:
    def __init__(self, store, jid):
        self.store, self.jid = store, jid
        self.grants = {}
        self.revoked = False
    def current_access(self, req, mid):
        if self.revoked:
            return None
        candidate = self.store.gateway.confirmed_candidate(request=req, journey_id=self.jid)
        turn = self.store.authority.turn(req, self.jid)
        if candidate is None or candidate.mission.mission_id != mid or turn is None:
            return None
        return MissionAccess(replace(turn, execution_allowed=True), candidate.intent.content_digest,
                             candidate.consent_evidence_id)
    def verified_approval(self, item):
        return self.grants.get(item.task.task_id)


def test_asgi_history_replay_revocation_and_timeout(flow):
    s,a,g,auth,store,c=flow
    p=start(s,c); q=confirm(s,a,c,p)
    url=path(p,'execution')
    assert c.get(url,headers=s.headers).status_code==403
    r=admit(c,s,p).json()
    no=c.get(url,headers=s.headers).json()
    assert no['dispatch_state']=='not_observed' and no['worker_state']=='not_observed'
    assert no['artifact_receipt_verified'] is no['execution_allowed'] is False
    authz=DispatchFixture(store,p['journey_id']);store.dispatch_authority=authz
    before=c.get(url,headers=s.headers).json();assert before['dispatch_state']=='no_dispatch_record'
    from starlette.requests import Request
    req=Request({'type':'http','headers':[(b'authorization',('Bearer '+s.token).encode())]})
    item=store.recover(req,r['mission_id'])[0]
    authz.grants[item.task.task_id]=VerifiedDispatchApproval('synthetic-dispatch',item.payload_sha256,'different-human',datetime.now(timezone.utc)+timedelta(minutes=2),True)
    store.prepare_dispatch(req,r['mission_id'],item.task.task_id)
    after=c.get(url,headers=s.headers).json()
    assert after['dispatch_state']=='dispatch_recorded' and after['dispatch_count']==1
    assert after['worker_state']=='not_observed' and after['artifact_receipt_verified'] is False
    assert after['persistence_receipt_id']==r['receipt_id'] and after==c.get(url,headers=s.headers).json()
    assert counts(store)==(1,2,1)
    assert c.get(url).status_code==401
    s.foreign=replace(B,tenant_id='foreign');assert c.get(url,headers=s.foreign_headers).status_code==403
    authz.grants.clear() # history still exists, not a live approval
    assert c.get(url,headers=s.headers).json()==after
    authz.revoked=True;assert c.get(url,headers=s.headers).status_code==403
    authz.revoked=False
    def timeout(*args):raise TimeoutError('private')
    store.dispatch_history=timeout
    rr=c.get(url,headers=s.headers);assert rr.status_code==503 and 'private' not in rr.text
    assert counts(store)==(1,2,1)
    # Feed an actual ASGI response to the actual JavaScript consumer.
    node=shutil.which('node')
    if node:
        js="""import assert from 'node:assert/strict';import {initialJourney,consumeJourney} from './src/features/jarvis/journeyPanel.mjs';import {validateMissionReadback} from './src/features/jarvis/missionPanel.mjs';import {validateExecutionObservation} from './src/features/jarvis/executionObservation.mjs';const [p,q,r,e]=JSON.parse(process.argv[1]);const state=consumeJourney(consumeJourney(initialJourney(p.journey_id),p),q);const v=validateExecutionObservation(state,validateMissionReadback(state,r),e);assert.equal(v.dispatchCount,1);assert.equal(v.syntheticCount,0);"""
        result=subprocess.run([node,'--input-type=module','-e',js,json.dumps([p,q,r,after])],cwd=FRONTEND,capture_output=True,text=True,timeout=15)
        assert result.returncode==0,result.stderr


def test_no_worker_read_without_current_history_authority(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);admit(c,s,p)
    def unexpected(*args):pytest.fail('unauthorized worker read')
    with TestClient(create_jarvis_lab_api(gateway=g,sessions=s,mission_store=store,lab_only=True,worker_read_ports=WorkerReadPorts(unexpected,unexpected))) as api:
        assert api.get(path(p,'execution'),headers=s.headers).json()['worker_state']=='not_observed'
        assert api.get(path(p,'execution'),headers=s.foreign_headers).status_code==403


def test_native_dg07_receipt_consumer(composed, monkeypatch):
    x=composed;p=x.reopen();p.ms.dispatch_authority=DispatchFixture(p.ms,x.jid)
    # The current R07 worker writes an inert native receipt, not an application.
    ports=WorkerReadPorts(p.store.outbox_page)
    service=ExecutionObservationLab(MissionStatusLab(store=p.ms,handoff=JarvisHandoffLab(p.ms.gateway)),ports)
    read=lambda:service.read(request=x.a.request,journey_id=x.jid)
    initial=read();assert initial['worker_state']=='not_observed'
    x.approve(x.intent);receipt=p.worker.run_once(x.intent,'worker')
    actual=read();assert actual['worker_state']=='synthetic_outbox_observed'
    assert actual['synthetic_receipts'][0]['receipt_ref']==receipt.receipt_ref
    assert actual['synthetic_receipts'][0]['task_id']==x.item.task.task_id
    assert actual['dispatch_count']==0 and actual['artifact_receipt_verified'] is actual['execution_allowed'] is False
    assert actual['synthetic_receipts'][0]['receipt_readback_verified'] is False
    assert read()==actual
    # Keep the actual native worker and store; only translate a synthetic
    # bearer to the fixture's server-owned identity. No payload authority.
    from starlette.requests import Request
    from secrets import token_urlsafe
    token=token_urlsafe(24); headers={'Authorization':'Bearer '+token}
    original_binding=x.a.authenticated_binding; original_turn=x.a.turn
    def binding(req):
        return original_binding(x.a.request) if isinstance(req,Request) and req.headers.get('authorization')==headers['Authorization'] else original_binding(req)
    def turn(req,jid):
        return original_turn(x.a.request,jid) if isinstance(req,Request) and binding(req)==x.a.binding else original_turn(req,jid)
    monkeypatch.setattr(x.a,'authenticated_binding',binding)
    monkeypatch.setattr(x.a,'turn',turn)
    with TestClient(create_jarvis_lab_api(gateway=p.ms.gateway,sessions=x.a,mission_store=p.ms,lab_only=True,worker_read_ports=ports)) as api:
        base='/lab/jarvis/journeys/'+x.jid
        snap=api.get(base,headers=headers).json(); persistence=api.get(base+'/mission',headers=headers).json()
        observed=api.get(base+'/execution',headers=headers)
        assert observed.status_code==200 and observed.json()==actual
        assert api.get(base+'/execution',headers={'Authorization':'Bearer forged'}).status_code==401
        if shutil.which('node'):
            js="""import assert from 'node:assert/strict';import {validateMissionReadback} from './src/features/jarvis/missionPanel.mjs';import {validateExecutionObservation,executionMessage} from './src/features/jarvis/executionObservation.mjs';const [p,r,e]=JSON.parse(process.argv[1]);const s={phase:p.phase,journeyId:p.journey_id,revision:p.revision,candidateId:p.candidate_id,intentId:p.intent_id,requestId:p.request_id};const v=validateExecutionObservation(s,validateMissionReadback(s,r),e);assert.equal(v.syntheticCount,1);assert.match(executionMessage(v),/não comprovada/);assert.match(executionMessage(v),/Aplicativo não comprovado/);"""
            res=subprocess.run(['node','--input-type=module','-e',js,json.dumps([snap,persistence,observed.json()])],cwd=FRONTEND,capture_output=True,text=True,timeout=15)
            assert res.returncode==0,res.stderr
    # Existing legacy reader rejects this R04-controlled tenant. Do not bypass.
    with pytest.raises(ValueError,match='R04_EXCLUSIVE_TENANT'):
        p.store._q.read_receipt(x.item.mission.tenant_id,x.item.mission.mission_id,x.item.task.task_id,1)
    service.ports=WorkerReadPorts(p.store.outbox_page,p.store._q.read_receipt)
    with pytest.raises(MissionStateUnknown):read()
    service.ports=ports
    # No write or completion is invoked by the read adapter.
    before=x.snapshot();read();assert before==x.snapshot()
    def wrong_scope(*args):
        rows=p.store.outbox_page(*args);rows[-1]['tenant']='foreign';return rows
    service.ports=WorkerReadPorts(wrong_scope,p.store._q.read_receipt)
    with pytest.raises(MissionStateUnknown):read()
    service.ports=WorkerReadPorts(p.store.outbox_page,lambda *a:None)
    with pytest.raises(MissionStateUnknown):read()
    service.ports=ports;p.ms.dispatch_authority.revoked=True
    with pytest.raises(PermissionError):read()

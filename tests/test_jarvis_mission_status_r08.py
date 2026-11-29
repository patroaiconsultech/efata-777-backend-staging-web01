"""HTTP -> real DG02 store -> HTTP readback, synthetic authority, SQLite only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
import json
import sqlite3
import subprocess
import shutil

import pytest
from fastapi.testclient import TestClient
from orkio_v2.runtime.mission_store_lab import Assignment, MissionStore
from orkio_v2.services.jarvis_gateway_lab import JarvisGatewayLab
from orkio_v2.services.jarvis_http_lab import create_jarvis_lab_api
from test_jarvis_http_lab import Sessions, start, confirm, path, ROOT, FRONTEND
from test_jarvis_journey_lab import JourneyFixture
from test_jarvis_mission_bridge_lab import B, C, T


class StoreAuthority:
    def __init__(self, sessions, authority):
        self.sessions, self.authority = sessions, authority
        self.allow = True

    def turn(self, request, jid):
        if self.sessions.authenticated_binding(request) != B:
            return None
        return replace(self.authority.context, internal_persistence_allowed=self.allow,
                       execution_allowed=False, external_write_allowed=False)

    def team(self, mission):
        return (Assignment('factory-fixture','app.preview'), Assignment('worker-fixture','queue.preview'))


@pytest.fixture
def flow(tmp_path):
    s, a = Sessions(), JourneyFixture()
    g = JarvisGatewayLab(sessions=s, authority=a)
    authority = StoreAuthority(s, a)
    db = tmp_path / 'missions.sqlite'
    store = MissionStore(db, gateway=g, authority=authority)
    app = create_jarvis_lab_api(gateway=g, sessions=s, mission_store=store, lab_only=True)
    with TestClient(app) as c:
        yield s, a, g, authority, store, c


def counts(store):
    with sqlite3.connect(store.path) as db:
        return tuple(db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('mission','task','dispatch_receipt'))


def admit(c,s,p,body=None):
    return c.post(path(p,'admit'),headers=s.headers,json={} if body is None else body)


def read(c,s,p):
    return c.get(path(p,'mission'),headers=s.headers)


def test_vertical_and_reopen(flow):
    s,a,g,auth,store,c=flow;p=start(s,c)
    assert read(c,s,p).status_code==403 and admit(c,s,p).status_code==403
    assert counts(store)==(0,0,0)
    assert c.post(path(p,'confirm'),headers=s.headers,json={}).json()==p
    q=confirm(s,a,c,p); assert q['mission_id'] is None
    assert read(c,s,p).status_code==403 and counts(store)==(0,0,0)
    r=admit(c,s,p);assert r.status_code==200,r.text;receipt=r.json()
    assert r.headers['cache-control']=='no-store'
    assert receipt['mission_id']==p['candidate_id'] and receipt['request_id']==C.request_id
    assert receipt['assignment_state']=='awaiting_approval' and receipt['worker_state']=='not_observed'
    assert receipt['durable'] is True and receipt['execution_allowed'] is False and receipt['task_count']==2
    assert counts(store)==(1,2,0) and read(c,s,p).json()==receipt and admit(c,s,p).json()==receipt
    assert T.transcript not in r.text and B.tenant_id not in r.text and s.token not in r.text
    reopened=MissionStore(store.path,gateway=g,authority=auth)
    with TestClient(create_jarvis_lab_api(gateway=g,sessions=s,mission_store=reopened,lab_only=True)) as other:
        assert read(other,s,p).json()==receipt and admit(other,s,p).json()==receipt
    assert counts(store)==(1,2,0)
    assert c.post(path(p,'execute'),headers=s.headers,json={}).status_code==404


@pytest.mark.parametrize('key',['tenant_id','user_id','mission_id','approval_id','execution_allowed','task_count','receipt_id','confirmed'])
def test_spoof(flow,key):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p)
    assert admit(c,s,p,{key:'SPOOF'}).status_code==422 and counts(store)==(0,0,0)


@pytest.mark.parametrize('key',['tenant_id','user_id','thread_id','session_id'])
def test_scope(flow,key):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);s.foreign=replace(B,**{key:'foreign'})
    assert c.post(path(p,'admit'),headers=s.foreign_headers,json={}).status_code==403
    assert c.get(path(p,'mission'),headers=s.foreign_headers).status_code==403
    assert counts(store)==(0,0,0)
    assert c.get(path(p,'mission')).status_code==401


def test_independent_persistence_denial(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);auth.allow=False
    assert admit(c,s,p).status_code==403 and counts(store)==(0,0,0)
    assert read(c,s,p).status_code==403


@pytest.mark.parametrize('kind',['cancel','disconnect'])
def test_end_persists_cancel_before_gateway(flow,kind):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);assert admit(c,s,p).status_code==200
    assert c.post(path(p,kind),headers=s.headers,json={}).status_code==200
    with sqlite3.connect(store.path) as db: assert db.execute('SELECT cancelled FROM mission').fetchone()==(1,)
    assert read(c,s,p).status_code==403 and admit(c,s,p).status_code==403
    assert counts(store)==(1,2,0)


def test_revocation_after_admission_denies_read_and_cancel_claim(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);assert admit(c,s,p).status_code==200
    a.confirmed=False
    assert read(c,s,p).status_code==403 and admit(c,s,p).status_code==403
    assert c.post(path(p,'cancel'),headers=s.headers,json={}).status_code==503
    assert counts(store)==(1,2,0)


def test_expired_confirmation(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p)
    a.receipt_expiry=datetime(2000,1,1,tzinfo=timezone.utc)
    assert admit(c,s,p).status_code==403 and counts(store)==(0,0,0)


def test_replay_parallel(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p)
    with ThreadPoolExecutor(4) as pool: rs=list(pool.map(lambda _:admit(c,s,p),range(8)))
    assert all(r.status_code==200 and r.json()==rs[0].json() for r in rs)
    assert counts(store)==(1,2,0)


def test_timeout_after_commit_then_readback(flow,monkeypatch):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);original=store.admit
    def late(*args):
        original(*args);raise TimeoutError('sensitive detail')
    monkeypatch.setattr(store,'admit',late)
    r=admit(c,s,p);assert r.status_code==503 and r.json()=={'detail':'JARVIS_MISSION_STATE_UNKNOWN'}
    assert counts(store)==(1,2,0);r=read(c,s,p);assert r.status_code==200 and r.json()['durable'] is True
    monkeypatch.setattr(store,'admit',original)
    assert admit(c,s,p).json()==r.json() and counts(store)==(1,2,0)


def test_real_node_reads_http_receipt(flow,tmp_path):
    node=shutil.which('node')
    if not node:pytest.skip('node unavailable')
    s,a,g,auth,store,c=flow;p=start(s,c);q=confirm(s,a,c,p);r=admit(c,s,p).json()
    z=c.post(path(p,'cancel'),headers=s.headers,json={}).json()
    f=tmp_path/'mission.json';f.write_text(json.dumps([p,q,r,z]))
    script="""
import assert from 'node:assert/strict';import {readFileSync} from 'node:fs';
import {initialJourney,consumeJourney} from './src/features/jarvis/journeyPanel.mjs';
import {validateMissionReadback} from './src/features/jarvis/missionPanel.mjs';
const [p,q,r,z]=JSON.parse(readFileSync(process.argv[1]));let s=consumeJourney(initialJourney(p.journey_id),p);
assert.equal(validateMissionReadback(s,r),null);s=consumeJourney(s,q);assert.equal(validateMissionReadback(s,r).missionId,r.mission_id);assert.equal(validateMissionReadback(s,{...r,execution_allowed:true}),null);s=consumeJourney(s,z);assert.equal(validateMissionReadback(s,r),null);
"""
    res=subprocess.run([node,'--input-type=module','-e',script,str(f)],cwd=FRONTEND,capture_output=True,text=True,timeout=15)
    assert res.returncode==0,res.stderr


def test_cancel_after_explicit_admission_denial_is_local(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p);auth.allow=False
    assert admit(c,s,p).status_code==403 and counts(store)==(0,0,0)
    r=c.post(path(p,'cancel'),headers=s.headers,json={})
    assert r.status_code==200 and r.json()['phase']=='cancelled' and r.json()['mission_id'] is None


def test_port_absent_or_wrong_gateway_fails_closed(flow):
    s,a,g,auth,store,c=flow;p=start(s,c);confirm(s,a,c,p)
    with TestClient(create_jarvis_lab_api(gateway=g,sessions=s,lab_only=True)) as old:
        assert admit(old,s,p).status_code==404 and read(old,s,p).status_code==404
    other=JarvisGatewayLab(sessions=s,authority=a)
    with pytest.raises(PermissionError):
        create_jarvis_lab_api(gateway=other,sessions=s,lab_only=True,mission_store=store)
    assert counts(store)==(0,0,0)

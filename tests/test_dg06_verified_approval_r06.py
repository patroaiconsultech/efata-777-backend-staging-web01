from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import secrets
import sqlite3
import pytest
from sqlalchemy.orm import Session
from sqlalchemy import select
from orkio_v2.models import NativeSession
from orkio_v2.services.native_auth import issue_session, revoke_session
from orkio_v2.services.dg06_verified_approval_r06 import NativeApprovalLedger, marketplace_intent, VerifiedMarketplaceProvider
from orkio_v2.services.dg08_marketplace_server import ProposalRequest
from test_dg06_approval_lab_r05 import authority
from test_dg08_marketplace_server_r04 import lab, check
from test_dg08_marketplace_verified_r05 import verified

@pytest.fixture
def native(authority,verified,tmp_path):
    x=authority; v=verified
    settings=SimpleNamespace(platform_owner_subject='',auth_mode='native_session',native_session_secret=secrets.token_hex(32),native_session_ttl_hours=12)
    with Session(x.lab.engine) as db:
        req=issue_session(db,principal=x.lab.a.principal,settings=settings)
        hum=issue_session(db,principal=x.state.human,settings=settings,mfa_verified=True)
        db.flush()
        for s in (req.session,hum.session):
            s.created_at=x.state.now-timedelta(seconds=1);s.expires_at=x.state.now+timedelta(hours=1)
        hum.session.mfa_verified_at=x.state.now
        state=SimpleNamespace(req=req.token,hum=hum.token,req_id=req.session.id,hum_id=hum.session.id)
        db.commit()
    args=x.args|dict(settings=settings,requester_cookie=lambda:state.req,approver_cookie=lambda:state.hum)
    ledger=NativeApprovalLedger(tmp_path/'native.sqlite3',**args)
    c=x.lab.c;r=ProposalRequest(c.plugin_id,c.version,c.artifact_sha256,4);i=marketplace_intent(x.intent.binding,r,1)
    provider=VerifiedMarketplaceProvider(ledger,i,r)
    def run(req=r,ports=v.ports,provider=provider):
        with Session(x.lab.engine) as db:
            return provider.preflight(req,session=db,settings=settings,ports=ports,plan_scopes={'lab':frozenset({'catalog.read'})},clock=lambda:x.state.now,enabled=True)
    def issue():
        rid=ledger.request(i);ledger.approve(rid,i);return rid
    return SimpleNamespace(x=x,v=v,s=state,l=ledger,i=i,r=r,p=provider,run=run,issue=issue,args=args,settings=settings)

def test_real_verified_consumer_and_durable_audit(native):
    n=native;before=n.v.snapshot();check(n.run(),'IAM_GRANT_DENIED');rid=n.l.request(n.i);check(n.run(),'IAM_GRANT_DENIED')
    n.l.approve(rid,n.i);check(n.run(),'ELIGIBLE_PROPOSAL_ONLY')
    other=NativeApprovalLedger(n.l.path,**n.args);p=VerifiedMarketplaceProvider(other,n.i,n.r)
    assert other.marketplace_port(n.i)(n.i.binding).grant_id==rid
    check(n.run(provider=p),'ELIGIBLE_PROPOSAL_ONLY')
    n.l.revoke(rid,n.i);check(n.run(provider=p),'IAM_GRANT_DENIED');check(n.run(),'IAM_GRANT_DENIED');assert n.v.snapshot()==before
    with sqlite3.connect(n.l.path) as db:
        assert db.execute('SELECT transition FROM approval_event ORDER BY seq').fetchall()==[('REQUESTED',),('APPROVED',),('REVOKED',)]
    assert n.s.req.encode() not in n.l.path.read_bytes() and n.s.hum.encode() not in n.l.path.read_bytes()

@pytest.mark.parametrize('mode',['no_cookie','forged_cookie','same_actor','missing_mfa','stale_mfa','revoked_session','test_auth'])
def test_invalid_approver(native,mode):
    n=native;rid=n.l.request(n.i)
    if mode=='no_cookie':n.s.hum=None
    if mode=='forged_cookie':n.s.hum='invalid'
    if mode=='same_actor':n.s.hum=n.s.req
    if mode=='test_auth':n.settings.auth_mode='test'
    with Session(n.x.lab.engine) as db:
        s=db.get(NativeSession,n.s.hum_id)
        if mode=='missing_mfa':s.mfa_verified_at=None
        if mode=='stale_mfa':s.mfa_verified_at=n.x.state.now-timedelta(minutes=6)
        if mode=='revoked_session':s.revoked_at=n.x.state.now
        db.commit()
    with pytest.raises(PermissionError):n.l.approve(rid,n.i)
    check(n.run(),'IAM_GRANT_DENIED')

@pytest.mark.parametrize('mode',['requester','approver'])
def test_native_logout_revokes_consumer(native,mode):
    n=native;n.issue();check(n.run(),'ELIGIBLE_PROPOSAL_ONLY')
    with Session(n.x.lab.engine) as db:
        assert revoke_session(db,token=n.s.req if mode=='requester' else n.s.hum,settings=n.settings);db.commit()
    check(n.run(),'IAM_GRANT_DENIED')

@pytest.mark.parametrize('field,value',[('requested_units',5),('requested_units',True),('plugin_id','other'),('version','2.0.0'),('artifact_sha256','0'*64)])
def test_request_bound(native,field,value):
    n=native;n.issue();req=replace(n.r,**{field:value})
    check(n.run(req),'APPROVAL_INTENT_MISMATCH')
    with pytest.raises(PermissionError):VerifiedMarketplaceProvider(n.l,n.i,req)

@pytest.mark.parametrize('field,value',[('revision',2),('revision',True),('purpose','execution'),('evidence_ref','forged')])
def test_evidence_bound(native,field,value):
    n=native;n.issue()
    def quota(b,t):
        e=n.p.resolve(b);assert n.p.verify_current(b,e)
        assert not n.p.verify_current(b,replace(e,**{field:value}))
        return n.v.ports.quota(b,t)
    check(n.run(ports=replace(n.v.ports,quota=quota)),'ELIGIBLE_PROPOSAL_ONLY')

def test_revoke_during_consumer(native):
    n=native;rid=n.issue();before=n.v.snapshot()
    def quota(b,t):
        q=n.v.ports.quota(b,t);n.l.revoke(rid,n.i);return q
    check(n.run(ports=replace(n.v.ports,quota=quota)),'IAM_GRANT_CHANGED');assert n.v.snapshot()==before

def test_legacy_approval_not_authority(native):
    n=native;old=n.x.ledger;i=n.i;rid=old.request(i);old.approve(rid,i)
    upgraded=NativeApprovalLedger(old.path,**n.args);p=VerifiedMarketplaceProvider(upgraded,i,n.r)
    check(n.run(provider=p),'IAM_GRANT_DENIED')

def test_requester_cookie_mismatch(native):
    n=native;n.s.req=n.s.hum
    with pytest.raises(PermissionError):n.l.request(n.i)


def test_direct_consumer_bypass_denied(native):
    from orkio_v2.services.dg08_marketplace_verified import preflight_verified
    n=native;n.issue()
    with Session(n.x.lab.engine) as db:
        result=preflight_verified(replace(n.r,requested_units=5),session=db,settings=n.settings,ports=replace(n.v.ports,iam=n.p),plan_scopes={'lab':frozenset({'catalog.read'})},clock=lambda:n.x.state.now,enabled=True)
    check(result,'IAM_GRANT_DENIED')
    assert n.p.resolve(n.i.binding) is None

"""EFATA-DG06 R06. Native-session-bound approval adapter, laboratory only.
No routes, no production DB schema, no grants to sensitive documents or execution.
Trusted server composition supplies session cookies and assignment, never agent input.
"""
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from sqlalchemy import select
from ..models import NativeSession
from .native_auth import session_digest
from .authorization import resolve_provisioned_roles
from .dg06_approval_lab import ApprovalLedger, Intent, fingerprint
from .dg08_marketplace_server import ProposalRequest
from .dg08_marketplace_quota import Binding, GrantSnapshot, ProposalDecision, MAX_UNITS, _fresh
from .dg08_marketplace_verified import GrantEvidence, PURPOSE, VerifiedPorts, preflight_verified

MAX_MFA_AGE = timedelta(minutes=5)


def _aware(value):
    if not isinstance(value, datetime):
        raise PermissionError('SESSION_TIME_DENIED')
    return value if value.utcoffset() is not None else value.replace(tzinfo=timezone.utc)


def marketplace_intent(binding, request, fence):
    """Canonicalize the exact server-resolved proposal, including requested units."""
    if type(binding) is not Binding or type(request) is not ProposalRequest:
        raise PermissionError('REQUEST_DENIED')
    c = binding.candidate
    if ((request.plugin_id, request.version, request.artifact_sha256) !=
            (c.plugin_id, c.version, c.artifact_sha256) or
            type(request.requested_units) is not int or not 0 < request.requested_units <= MAX_UNITS):
        raise PermissionError('REQUEST_DENIED')
    digest = sha256(json.dumps(['marketplace.proposal.v1', request.plugin_id, request.version,
        request.artifact_sha256, request.requested_units], separators=(',', ':')).encode()).hexdigest()
    intent = Intent(binding, 'marketplace', digest, fence)
    fingerprint(intent)
    return intent


class NativeApprovalLedger(ApprovalLedger):
    """A separate local ledger; proof rows are written atomically with decisions.

    Session verification is read-only against canonical IAM. Session IDs, never
    credentials/tokens, are recorded. No claim of distributed atomicity or MFA
    challenge execution. Pre-existing R05 rows lack proof and are denied here.
    """
    def __init__(self, path, *, requester_cookie, approver_cookie, **kwargs):
        # The callbacks return native bearer cookies from trusted request adapters.
        # The inherited human_port is not an authority in this subclass.
        self.requester_cookie = requester_cookie
        self.approver_cookie = approver_cookie
        super().__init__(path, **kwargs)
        with self._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS native_proof (
                approval_id TEXT PRIMARY KEY, requester_session TEXT NOT NULL,
                approver_session TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS approval_event (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, approval_id TEXT NOT NULL,
                digest TEXT NOT NULL, tenant TEXT NOT NULL, actor TEXT NOT NULL,
                transition TEXT NOT NULL, observed REAL NOT NULL)''')

    def _native(self, *, token=None, session_id=None, mfa=False):
        from ..auth import Principal
        now = self._now()
        if getattr(self.settings, 'auth_mode', None) not in ('native_session', 'native_or_oidc'):
            raise PermissionError('NATIVE_AUTH_REQUIRED')
        if not isinstance(getattr(self.settings,'native_session_secret',None), str) or len(self.settings.native_session_secret)<32:
            raise PermissionError('NATIVE_AUTH_REQUIRED')
        with self.sessions() as db:
            if session_id is None:
                if type(token) is not str or not 1 <= len(token) <= 512:
                    raise PermissionError('SESSION_REQUIRED')
                s = db.scalar(select(NativeSession).where(NativeSession.session_hash == session_digest(token,self.settings)))
            else:
                s = db.get(NativeSession,session_id)
            if s is None or s.revoked_at is not None or not _aware(s.created_at)<=now<_aware(s.expires_at):
                raise PermissionError('SESSION_DENIED')
            if mfa and (not s.mfa_verified_at or not timedelta(0)<=now-_aware(s.mfa_verified_at)<=MAX_MFA_AGE):
                raise PermissionError('RECENT_MFA_REQUIRED')
            from ..models import User
            user=db.get(User,s.user_id)
            if user is None: raise PermissionError('IDENTITY_DENIED')
            roles=resolve_provisioned_roles(db,tenant_id=s.tenant_id,user_id=s.user_id,external_subject=user.external_subject,settings=self.settings)
            return Principal(user.id,s.tenant_id,roles,external_subject=user.external_subject),s.id

    @staticmethod
    def _same(a,b):
        return (a.tenant_id,a.user_id,a.external_subject)==(b.tenant_id,b.user_id,b.external_subject)

    def _requester(self,intent):
        canonical=super()._assignment(intent)
        p,s=self._native(token=self.requester_cookie())
        if not self._same(canonical,p): raise PermissionError('REQUESTER_SESSION_MISMATCH')
        return p,s

    def _event(self,db,rid,digest,p,transition):
        db.execute('INSERT INTO approval_event(approval_id,digest,tenant,actor,transition,observed) VALUES (?,?,?,?,?,?)',
                   (rid,digest,p.tenant_id,p.user_id,transition,self._now().timestamp()))

    def request(self,intent,*,ttl=timedelta(minutes=5)):
        # Keep request + session binding + event in one ledger transaction.
        from uuid import uuid4
        digest=fingerprint(intent)
        if not isinstance(ttl,timedelta) or not timedelta(0)<ttl<=timedelta(minutes=5): raise PermissionError('TTL_DENIED')
        with self._tx() as db:
            p,s=self._requester(intent); rid=uuid4().hex
            db.execute('INSERT INTO approval(id,digest,tenant,requester,requester_subject,state,expires,kind) VALUES (?,?,?,?,?,?,?,?)',
                       (rid,digest,p.tenant_id,p.user_id,p.external_subject,'REQUESTED',(self._now()+ttl).timestamp(),intent.kind))
            db.execute('INSERT INTO native_proof VALUES (?,?,?)',(rid,s,''))
            self._event(db,rid,digest,p,'REQUESTED')
            return rid

    def approve(self,rid,intent):
        from .dg06_approval_lab import ExecutionApproval
        digest=fingerprint(intent)
        with self._tx() as db:
            p,s=self._requester(intent); human,hs=self._native(token=self.approver_cookie(),mfa=True)
            self._approver(human,p)
            row=db.execute('SELECT * FROM approval WHERE id=? AND digest=?',(rid,digest)).fetchone()
            proof=db.execute('SELECT * FROM native_proof WHERE approval_id=?',(rid,)).fetchone()
            if (not row or not proof or proof['requester_session']!=s or row['state']!='REQUESTED' or row['expires']<=self._now().timestamp() or
                (row['tenant'],row['requester'],row['requester_subject'])!=(p.tenant_id,p.user_id,p.external_subject)):
                raise PermissionError('REQUEST_DENIED')
            db.execute("UPDATE approval SET state='APPROVED',approver=?,approver_subject=? WHERE id=?",(human.user_id,human.external_subject,rid))
            db.execute('UPDATE native_proof SET approver_session=? WHERE approval_id=?',(hs,rid))
            self._event(db,rid,digest,human,'APPROVED')
            return ExecutionApproval(rid,digest,human.user_id,datetime.fromtimestamp(row['expires'],timezone.utc))

    def revoke(self,rid,intent):
        from ..auth import Principal
        digest=fingerprint(intent)
        with self._tx() as db:
            row=db.execute('SELECT * FROM approval WHERE id=? AND digest=?',(rid,digest)).fetchone()
            proof=db.execute('SELECT * FROM native_proof WHERE approval_id=?',(rid,)).fetchone()
            if not row or not proof: raise PermissionError('REQUEST_DENIED')
            human,_=self._native(token=self.approver_cookie(),mfa=True)
            requester=Principal(row['requester'],row['tenant'],(),external_subject=row['requester_subject'])
            self._approver(human,requester)
            if row['state']!='REVOKED':
                db.execute("UPDATE approval SET state='REVOKED' WHERE id=?",(rid,))
                self._event(db,rid,digest,human,'REVOKED')

    def _current(self,db,intent):
        value=super()._current(db,intent)
        if value is None:return None
        row,now=value
        proof=db.execute('SELECT * FROM native_proof WHERE approval_id=?',(row['id'],)).fetchone()
        if not proof or not proof['approver_session']:return None
        # Recheck persisted sessions even when consumed by a worker without a cookie.
        requester,_=self._native(session_id=proof['requester_session'])
        approver,_=self._native(session_id=proof['approver_session'],mfa=True)
        if ((requester.tenant_id,requester.user_id,requester.external_subject)!=(row['tenant'],row['requester'],row['requester_subject']) or
            (approver.tenant_id,approver.user_id,approver.external_subject)!=(row['tenant'],row['approver'],row['approver_subject'])):return None
        return row,now


class VerifiedMarketplaceProvider:
    """Per-intent, per-request port; not reusable as an arbitrary provider."""
    def __init__(self,ledger,intent,request):
        if type(ledger) is not NativeApprovalLedger or marketplace_intent(intent.binding,request,intent.fence)!=intent:
            raise PermissionError('INTENT_DENIED')
        self.ledger=ledger; self.intent=intent; self.request=request
        self._bound_call=ContextVar("dg06_bound_preflight",default=False)

    def resolve(self,binding):
        if self._bound_call.get() is not True or binding!=self.intent.binding:return None
        snapshot=self.ledger.marketplace_port(self.intent)(binding)
        if snapshot is None:return None
        # Revision 1 per immutable unique approval ID; revocation terminal.
        return GrantEvidence(snapshot,1,PURPOSE,snapshot.grant_id)

    def verify_current(self,binding,evidence):
        try:
            current=self.resolve(binding)
            if type(evidence) is not GrantEvidence or current is None:return False
            s=evidence.snapshot; c=current.snapshot
            return (type(s) is GrantSnapshot and evidence.schema==current.schema and evidence.purpose==current.purpose and
                    type(evidence.revision) is int and evidence.revision==1 and evidence.evidence_ref==current.evidence_ref and
                    s.binding==c.binding and s.grant_id==c.grant_id and s.allowed is True and s.revoked is False and
                    s.expires_at==c.expires_at and _fresh(self.ledger._now(),s.observed_at,s.expires_at))
        except Exception:return False

    def preflight(self,request,*,session,settings,ports,plan_scopes,clock,enabled=False):
        # DG08's binding alone does not include quantity. Enforce equality here.
        try:
            if (type(ports) is not VerifiedPorts or request!=self.request or
                marketplace_intent(self.intent.binding,request,self.intent.fence)!=self.intent):
                return ProposalDecision('APPROVAL_INTENT_MISMATCH')
        except Exception:
            return ProposalDecision('APPROVAL_INTENT_MISMATCH')
        token=self._bound_call.set(True)
        try:
            return preflight_verified(request,session=session,settings=settings,ports=replace(ports,iam=self),
                                      plan_scopes=plan_scopes,clock=clock,enabled=enabled)
        finally:
            self._bound_call.reset(token)

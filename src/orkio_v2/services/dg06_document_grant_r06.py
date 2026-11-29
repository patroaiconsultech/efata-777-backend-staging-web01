"""EFATA-DG06 DocumentGrant.v1 proposal, persistent local metadata-only ledger.
Never grants runtime document access; G1, PG, shared history and derived lineage
are not ratified. Only single-participant direct chat considered for proposal.
No storage/blob access or route. All authority comes from trusted composition.
"""
from datetime import timedelta
from hashlib import sha256
import json
from uuid import uuid4
from sqlalchemy import select
from ..models import KnowledgeDocument, ThreadParticipant
from ..runtime.contracts import RuntimeRouteFamily, RuntimeChannel, CanonicalTurnContext
from .dg08_marketplace_server import ServerAssignment
from .dg06_verified_approval_r06 import NativeApprovalLedger, _aware
from .dg06_approval_lab import ID, DIGEST
from .thread_access_policy import require_thread_access, require_message_read
from .thread_agent_grants import require_agents_allowed

POLICY='DocumentGrant.v1-draft-r06'
DENY='DENY_PROPOSED_CONTRACT'
MATCH='MATCH_PROPOSAL_ONLY_RUNTIME_DENY'

class DocumentGrantLedger:
    def __init__(self,authority):
        if type(authority) is not NativeApprovalLedger: raise PermissionError('LAB_AUTHORITY_REQUIRED')
        self.authority=authority
        with authority._tx() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS document_grant_r06 (
                id TEXT PRIMARY KEY, binding TEXT NOT NULL, tenant TEXT NOT NULL,
                subject_kind TEXT NOT NULL CHECK(subject_kind IN ('USER','AGENT')),
                requester TEXT NOT NULL, requester_subject TEXT NOT NULL, requester_session TEXT NOT NULL,
                approver TEXT, approver_subject TEXT, approver_session TEXT,
                state TEXT NOT NULL CHECK(state IN ('REQUESTED','APPROVED','REVOKED')), expires REAL NOT NULL)''')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS document_grant_r06_live ON document_grant_r06(binding,subject_kind) WHERE state!='REVOKED'")

    def _binding(self,document_id):
        a=self.authority; assignment=a.assignment()
        if type(assignment) is not ServerAssignment or type(assignment.turn) is not CanonicalTurnContext:
            raise PermissionError(DENY)
        t=assignment.turn; p=assignment.principal
        if (t.route_family!=RuntimeRouteFamily.DIRECT_AGENT or t.channel!=RuntimeChannel.CHAT_JSON or
            t.ownership_locked is not True or t.execution_allowed is not True or
            t.turn_owner_agent_id!=t.resolved_agent_id or (t.tenant_id,t.user_id)!=(p.tenant_id,p.user_id) or
            not all(type(v) is str and ID.fullmatch(v) for v in (document_id,t.tenant_id,t.user_id,t.thread_id,t.turn_owner_agent_id))):
            raise PermissionError(DENY)
        now=a._now()
        with a.sessions() as db:
            a._roles(db,p)
            member=require_thread_access(db,thread_id=t.thread_id,tenant_id=t.tenant_id,user_id=t.user_id,require_write=True).participant
            require_message_read(member);require_agents_allowed(member,[t.turn_owner_agent_id],is_admin=False)
            audience=db.scalars(select(ThreadParticipant).where(ThreadParticipant.tenant_id==t.tenant_id,ThreadParticipant.thread_id==t.thread_id,ThreadParticipant.active.is_(True))).all()
            # Shared or ambiguous audience denied. Future membership/history still unproven.
            if len(audience)!=1 or audience[0].user_id!=p.user_id: raise PermissionError(DENY)
            d=db.scalar(select(KnowledgeDocument).where(KnowledgeDocument.id==document_id,KnowledgeDocument.tenant_id==t.tenant_id))
            if (d is None or d.status!='ACTIVE' or d.classification not in ('confidential','restricted') or
                d.scope not in ('PERSONAL','INSTITUTIONAL') or (d.scope=='PERSONAL' and d.owner_user_id!=p.user_id) or
                (d.scope=='INSTITUTIONAL' and d.owner_user_id is not None) or
                (d.agent_id is not None and d.agent_id!=t.turn_owner_agent_id) or type(d.version) is not int or d.version<1 or
                type(d.sha256) is not str or not DIGEST.fullmatch(d.sha256) or
                type(d.allowed_purposes) is not list or 'chat' not in d.allowed_purposes or
                (d.effective_from is not None and _aware(d.effective_from)>now) or
                (d.expires_at is not None and _aware(d.expires_at)<=now)):
                raise PermissionError(DENY)
            # Pin physical and logical version, exact bytes, policy metadata and audience.
            snapshot=[POLICY,d.tenant_id,d.id,d.logical_document_id,d.version,d.sha256,d.classification,d.scope,d.owner_user_id,d.agent_id,
                      sorted(d.allowed_purposes),str(d.effective_from),str(d.expires_at),str(d.updated_at),t.thread_id,t.user_id,t.turn_owner_agent_id,'chat']
            digest=sha256(json.dumps(snapshot,separators=(',',':')).encode()).hexdigest()
        return p,digest

    def _requester(self,document_id):
        p,digest=self._binding(document_id);who,s=self.authority._native(token=self.authority.requester_cookie())
        if not self.authority._same(p,who):raise PermissionError(DENY)
        return who,s,digest

    def request(self,document_id,kind,*,ttl=timedelta(minutes=5)):
        a=self.authority
        if kind not in ('USER','AGENT') or not isinstance(ttl,timedelta) or not timedelta(0)<ttl<=timedelta(minutes=5):raise PermissionError(DENY)
        with a._tx() as db:
            p,s,digest=self._requester(document_id);rid=uuid4().hex
            db.execute('INSERT INTO document_grant_r06(id,binding,tenant,subject_kind,requester,requester_subject,requester_session,state,expires) VALUES (?,?,?,?,?,?,?,?,?)',
                       (rid,digest,p.tenant_id,kind,p.user_id,p.external_subject,s,'REQUESTED',(a._now()+ttl).timestamp()))
            a._event(db,rid,digest,p,'DOCUMENT_REQUESTED');return rid

    def approve(self,rid,document_id):
        a=self.authority
        with a._tx() as db:
            p,s,digest=self._requester(document_id);human,hs=a._native(token=a.approver_cookie(),mfa=True);a._approver(human,p)
            row=db.execute('SELECT * FROM document_grant_r06 WHERE id=? AND binding=?',(rid,digest)).fetchone()
            if (not row or row['state']!='REQUESTED' or row['expires']<=a._now().timestamp() or
                (row['tenant'],row['requester'],row['requester_subject'],row['requester_session'])!=(p.tenant_id,p.user_id,p.external_subject,s)):
                raise PermissionError(DENY)
            db.execute("UPDATE document_grant_r06 SET state='APPROVED',approver=?,approver_subject=?,approver_session=? WHERE id=?",(human.user_id,human.external_subject,hs,rid))
            a._event(db,rid,digest,human,'DOCUMENT_APPROVED')

    def revoke(self,rid):
        # No document read required to revoke. Revocation is possible after ACL loss.
        from ..auth import Principal
        a=self.authority
        with a._tx() as db:
            row=db.execute('SELECT * FROM document_grant_r06 WHERE id=?',(rid,)).fetchone()
            if not row:raise PermissionError(DENY)
            human,_=a._native(token=a.approver_cookie(),mfa=True)
            a._approver(human,Principal(row['requester'],row['tenant'],(),external_subject=row['requester_subject']))
            if row['state']!='REVOKED':
                db.execute("UPDATE document_grant_r06 SET state='REVOKED' WHERE id=?",(rid,))
                a._event(db,rid,row['binding'],human,'DOCUMENT_REVOKED')

    def evaluate(self,document_id):
        a=self.authority
        try:
            with a._tx() as db:
                p,digest=self._binding(document_id); now=a._now()
                rows=db.execute("SELECT * FROM document_grant_r06 WHERE binding=? AND state='APPROVED'",(digest,)).fetchall()
                if len(rows)!=2 or {r['subject_kind'] for r in rows}!={'USER','AGENT'}:return DENY
                for row in rows:
                    if row['expires']<=now.timestamp():return DENY
                    requester,_=a._native(session_id=row['requester_session']);human,_=a._native(session_id=row['approver_session'],mfa=True)
                    if not a._same(requester,p) or (human.tenant_id,human.user_id,human.external_subject)!=(row['tenant'],row['approver'],row['approver_subject']):return DENY
                    a._approver(human,requester)
                return MATCH # explicitly never an ALLOW
        except Exception:return DENY

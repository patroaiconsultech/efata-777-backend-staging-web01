"""DG08 R07 V2: local mission-bound proposal gate, never an executor.
Trusted composition only. Uses R06 native IAM and existing DG07 advisory quota.
The private SQLite journal deduplicates proposal issuance, not execution or money.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from hashlib import sha256

from orkio_v2.runtime.mission_store_lab import MissionStore, WorkItem
from orkio_v2.services.dg06_approval_lab import fingerprint
from orkio_v2.services.dg06_verified_approval_r06 import (
    NativeApprovalLedger, VerifiedMarketplaceProvider, marketplace_intent,
)
from orkio_v2.services.dg08_marketplace_quota import Binding, ProposalDecision
from orkio_v2.services.dg08_marketplace_server import ProposalRequest, ServerAssignment
from orkio_v2.services.dg08_marketplace_verified import VerifiedPorts
from marketplace_ledger_r06 import TenantQuotaReader
from worker_r04 import SyntheticStore

SCHEMA = 'MarketplaceGate.v1-draft'

@dataclass(frozen=True, slots=True)
class GateResult:
    decision: ProposalDecision
    receipt_id: str | None = None
    schema: str = SCHEMA

    @property
    def proposal_only(self): return True
    @property
    def execution_allowed(self): return False
    @property
    def charge_allowed(self): return False
    @property
    def reservation_allowed(self): return False
    @property
    def installation_allowed(self): return False


def _deny(reason):
    return GateResult(ProposalDecision(reason))


class ProposalJournal:
    """One local database per trusted composition; no reuse as billing/queue ledger."""
    def __init__(self, path, *, lab_only=False):
        if lab_only is not True or not isinstance(path, Path) or not path.is_absolute() or path.suffix != '.sqlite3':
            raise PermissionError('LAB_JOURNAL_REQUIRED')
        self.path = path
        with self.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS dg08_proposal (intent TEXT PRIMARY KEY, grant_ref TEXT UNIQUE NOT NULL, receipt TEXT UNIQUE NOT NULL)')

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


def check_marketplace(request, *, mission_store, authenticated_request, journey_id,
                      ledger, intent, queue, journal, catalog, review, plan_scopes,
                      clock, lab_only=False):
    """Check only one persisted assignment; no grant issuance, reservation or dispatch.

    All keyword arguments are trusted lab bootstrap, not public request fields.
    A missing grant yields proposal_only with no receipt, no eligible proposal.
    A successful receipt is single-use advisory evidence, not authorization.
    """
    if lab_only is not True: return _deny('DISABLED')
    if type(ledger) is not NativeApprovalLedger: return _deny('NATIVE_GRANT_PROVIDER_REQUIRED')
    if type(mission_store) is not MissionStore or type(journal) is not ProposalJournal:
        return _deny('MISSION_OR_JOURNAL_UNAVAILABLE')
    if type(queue) is not SyntheticStore or queue.engine.dialect.name != 'sqlite':
        return _deny('QUOTA_PROVIDER_UNAVAILABLE')
    # An accidental reuse of another local DB as journal is forbidden.
    if journal.path.resolve() in (Path(mission_store.path).resolve(), ledger.path.resolve()):
        return _deny('JOURNAL_ISOLATION_REQUIRED')
    try:
        if type(request) is not ProposalRequest or marketplace_intent(intent.binding,request,intent.fence)!=intent:
            return _deny('APPROVAL_INTENT_MISMATCH')
        b = intent.binding
        digest = fingerprint(intent)
        provider = VerifiedMarketplaceProvider(ledger,intent,request)
        quota = TenantQuotaReader(queue,intent.fence)
        def assignment():
            a = ledger.assignment()
            if type(a) is not ServerAssignment or type(b) is not Binding:
                raise PermissionError('ASSIGNMENT_DENIED')
            items = mission_store.pending(authenticated_request,journey_id)
            matches = [i for i in items if type(i) is WorkItem and i.mission==a.mission and i.task==a.task and i.state=='awaiting_approval']
            if len(matches)!=1: raise PermissionError('PERSISTED_ASSIGNMENT_DENIED')
            return a
        # The journal serializes proposal issuance across local processes. It does
        # not make independent IAM/queue databases an atomic transaction.
        with journal.transaction() as db:
            if db.execute('SELECT 1 FROM dg08_proposal WHERE intent=?',(digest,)).fetchone():
                return _deny('REPLAY_DENIED')
            ports = VerifiedPorts(assignment,catalog,review,quota.read)
            # Use a fresh ORM session for each authority check (no cached entitlement).
            def observe():
                with ledger.sessions() as session:
                    return provider.preflight(request,session=session,settings=ledger.settings,
                        ports=ports,plan_scopes=plan_scopes,clock=clock,enabled=True)
            first=observe()
            if first.proposal is None: return GateResult(first)
            # Re-read live mission, membership, grant, catalog and quota. A change
            # between observations cannot be promoted into a receipt.
            second=observe()
            if second.proposal is None: return GateResult(second)
            p,q=first.proposal,second.proposal
            if (p.binding,p.grant_ref,p.review_id,p.requested_units,p.unit)!=(q.binding,q.grant_ref,q.review_id,q.requested_units,q.unit):
                return _deny('AUTHORITY_CHANGED')
            if clock()>=min(p.expires_at,q.expires_at): return _deny('SERVER_FACTS_EXPIRED')
            if db.execute('SELECT 1 FROM dg08_proposal WHERE grant_ref=?',(q.grant_ref,)).fetchone():
                return _deny('REPLAY_DENIED')
            receipt=sha256((SCHEMA+':'+digest+':'+q.grant_ref).encode()).hexdigest()
            db.execute('INSERT INTO dg08_proposal VALUES (?,?,?)',(digest,q.grant_ref,receipt))
            return GateResult(second,receipt)
    except Exception:
        return _deny('SERVER_AUTHORITY_DENIED')

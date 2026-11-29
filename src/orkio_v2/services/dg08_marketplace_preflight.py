"""DG08 isolated marketplace review policy. Never installs or executes tools.

Inputs to review_candidate are server-resolved proposals and policy snapshots,
not raw HTTP claims. This module has no authority to mint grants or tokens.
"""
from dataclasses import dataclass
from datetime import datetime
import re

_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,79}", re.ASCII)
_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", re.ASCII)
_DIGEST = re.compile(r"[0-9a-f]{64}", re.ASCII)
# Only explicitly reviewed read-only operations are in the initial vocabulary.
# Extensions require a new policy revision, not wildcard interpretation.
READ_SCOPES = frozenset({"catalog.read", "documents.read", "calendar.read"})
POLICY_VERSION = "0.1.0-proposal"


@dataclass(frozen=True, slots=True)
class Candidate:
    plugin_id: str
    version: str
    artifact_sha256: str
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class ReviewContext:
    tenant_id: str
    user_id: str
    now: datetime
    enabled: bool = False


@dataclass(frozen=True, slots=True)
class ReviewRecord:
    tenant_id: str
    user_id: str
    candidate: Candidate
    approval_id: str
    expires_at: datetime
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    reason: str
    eligible_for_review: bool = False
    # No decision from this module authorizes execution or installation.
    @property
    def execution_allowed(self) -> bool:
        return False


def _matches(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and len(value) <= 100 and pattern.fullmatch(value) is not None


def _identity(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 160 and value == value.strip() and not any(ord(c) < 33 or ord(c) == 127 for c in value)


def _aware(value: object) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _valid(candidate: Candidate) -> bool:
    return (
        isinstance(candidate, Candidate)
        and _matches(_ID, candidate.plugin_id)
        and _matches(_VERSION, candidate.version)
        and _matches(_DIGEST, candidate.artifact_sha256)
        and isinstance(candidate.scopes, frozenset)
        and bool(candidate.scopes)
        and candidate.scopes <= READ_SCOPES
    )


def review_candidate(*, candidate: Candidate, context: ReviewContext,
                     trusted_catalog: tuple[Candidate, ...],
                     record: ReviewRecord | None) -> ReviewDecision:
    """Pure, fail-closed check; success only means eligible for further review.

    Catalog, clock and record must originate in trusted backend components.
    Caller must independently verify artifact bytes, IAM, durable revocation,
    budget and executor policy before any real installation. Not an IAM API.
    """
    if context.enabled is not True:
        return ReviewDecision("DISABLED")
    if not (_identity(context.tenant_id) and _identity(context.user_id) and _aware(context.now)):
        return ReviewDecision("INVALID_CONTEXT")
    if not _valid(candidate):
        return ReviewDecision("INVALID_OR_UNSUPPORTED_CANDIDATE")
    matching = [c for c in trusted_catalog if c.plugin_id == candidate.plugin_id and c.version == candidate.version]
    if len(matching) != 1 or matching[0] != candidate:
        return ReviewDecision("CATALOG_PIN_MISMATCH")
    if record is None or not _identity(record.approval_id):
        return ReviewDecision("REVIEW_RECORD_REQUIRED")
    if (record.tenant_id, record.user_id) != (context.tenant_id, context.user_id):
        return ReviewDecision("REVIEW_SUBJECT_MISMATCH")
    if record.candidate != candidate:
        return ReviewDecision("REVIEW_PIN_MISMATCH")
    if record.revoked is not False:
        return ReviewDecision("REVIEW_REVOKED")
    if not _aware(record.expires_at) or record.expires_at <= context.now:
        return ReviewDecision("REVIEW_EXPIRED_OR_INVALID")
    return ReviewDecision("ELIGIBLE_FOR_FURTHER_REVIEW", True)

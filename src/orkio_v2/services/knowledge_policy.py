from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import Principal
from ..models import KnowledgeDocument, KnowledgeScope, KnowledgeStatus, Membership


@dataclass(frozen=True, slots=True)
class KnowledgePolicyError(RuntimeError):
    code: str
    status_code: int = 403

    def __str__(self) -> str:
        return self.code


_ADMIN_ROLES = {"admin", "orkio_admin", "owner", "superadmin", "platform_owner"}


def normalize_scope(value: str) -> str:
    scope = str(value or "").strip().upper()
    allowed = {item.value for item in KnowledgeScope}
    if scope not in allowed:
        raise KnowledgePolicyError("KNOWLEDGE_SCOPE_INVALID", 422)
    return scope


def is_tenant_admin(principal: Principal) -> bool:
    return bool(_ADMIN_ROLES.intersection(principal.roles))


def is_platform_owner(principal: Principal) -> bool:
    # Deliberately exact. `superadmin` is not sufficient unless canonical
    # provisioning also derived the dedicated `platform_owner` role.
    return "platform_owner" in principal.roles


def assert_upload_allowed(scope: str, principal: Principal) -> None:
    scope = normalize_scope(scope)
    if scope == KnowledgeScope.personal.value:
        return
    if scope == KnowledgeScope.institutional.value:
        if not is_tenant_admin(principal):
            raise KnowledgePolicyError("KNOWLEDGE_INSTITUTIONAL_ADMIN_REQUIRED")
        return
    if scope == KnowledgeScope.platform.value:
        if not is_platform_owner(principal):
            raise KnowledgePolicyError("KNOWLEDGE_PLATFORM_OWNER_REQUIRED")
        return
    raise KnowledgePolicyError("KNOWLEDGE_SCOPE_INVALID", 422)


def assert_list_allowed(scope: str, principal: Principal) -> None:
    scope = normalize_scope(scope)
    if scope == KnowledgeScope.personal.value:
        return
    if scope == KnowledgeScope.institutional.value and is_tenant_admin(principal):
        return
    if scope == KnowledgeScope.platform.value and is_platform_owner(principal):
        return
    if scope == KnowledgeScope.institutional.value:
        raise KnowledgePolicyError("KNOWLEDGE_INSTITUTIONAL_ADMIN_REQUIRED")
    raise KnowledgePolicyError("KNOWLEDGE_PLATFORM_OWNER_REQUIRED")


def assert_document_visible_for_management(
    document: KnowledgeDocument,
    principal: Principal,
) -> None:
    """Fail closed and avoid cross-tenant existence disclosure."""
    if document.scope == KnowledgeScope.platform.value:
        if not is_platform_owner(principal):
            raise KnowledgePolicyError("KNOWLEDGE_NOT_FOUND", 404)
        return

    if document.tenant_id != principal.tenant_id:
        raise KnowledgePolicyError("KNOWLEDGE_NOT_FOUND", 404)

    if document.scope == KnowledgeScope.personal.value:
        if document.owner_user_id != principal.user_id:
            raise KnowledgePolicyError("KNOWLEDGE_NOT_FOUND", 404)
        return

    if document.scope == KnowledgeScope.institutional.value:
        if not is_tenant_admin(principal):
            raise KnowledgePolicyError("KNOWLEDGE_NOT_FOUND", 404)
        return

    raise KnowledgePolicyError("KNOWLEDGE_NOT_FOUND", 404)


# Phase 0: no positive document grants are ratified. Exact values only.
PHASE0_CONTENT_CLASSIFICATIONS = ("public", "internal")


def may_consume_without_document_grants(classification: object) -> bool:
    return isinstance(classification, str) and classification in PHASE0_CONTENT_CLASSIFICATIONS


def assert_phase0_content_allowed(classification: object) -> None:
    if not may_consume_without_document_grants(classification):
        raise KnowledgePolicyError("KNOWLEDGE_DOCUMENT_GRANTS_REQUIRED")


def assert_can_publish(document: KnowledgeDocument, principal: Principal) -> None:
    assert_document_visible_for_management(document, principal)
    if document.scope == KnowledgeScope.personal.value:
        raise KnowledgePolicyError("KNOWLEDGE_PERSONAL_PUBLISH_NOT_APPLICABLE", 409)
    if document.status != KnowledgeStatus.draft.value:
        raise KnowledgePolicyError("KNOWLEDGE_PUBLISH_REQUIRES_DRAFT", 409)
    assert_phase0_content_allowed(document.classification)


def assert_can_revoke(document: KnowledgeDocument, principal: Principal) -> None:
    assert_document_visible_for_management(document, principal)
    if document.scope == KnowledgeScope.personal.value:
        raise KnowledgePolicyError("KNOWLEDGE_PERSONAL_REVOKE_NOT_APPLICABLE", 409)
    if document.status != KnowledgeStatus.active.value:
        raise KnowledgePolicyError("KNOWLEDGE_REVOKE_REQUIRES_ACTIVE", 409)


def assert_can_supersede(document: KnowledgeDocument, principal: Principal) -> None:
    assert_document_visible_for_management(document, principal)
    if document.scope == KnowledgeScope.personal.value:
        raise KnowledgePolicyError("KNOWLEDGE_PERSONAL_SUPERSEDE_NOT_APPLICABLE", 409)
    if document.status != KnowledgeStatus.active.value:
        raise KnowledgePolicyError("KNOWLEDGE_SUPERSEDE_REQUIRES_ACTIVE", 409)


def assert_can_delete(document: KnowledgeDocument, principal: Principal) -> None:
    assert_document_visible_for_management(document, principal)
    if document.scope == KnowledgeScope.personal.value:
        return
    if document.status == KnowledgeStatus.draft.value:
        return
    raise KnowledgePolicyError("KNOWLEDGE_DELETE_REQUIRES_PERSONAL_OR_DRAFT", 409)


# Read authorization is checked against scalar DB values, not the identity map.
# This is a local revalidation barrier, not a distributed revocation lock.
_CONTENT_FIELDS = (
    "id", "tenant_id", "owner_user_id", "scope", "agent_id", "classification",
    "status", "logical_document_id", "version", "sha256", "storage_key",
    "effective_from", "expires_at", "allowed_purposes",
)


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def phase0_read_snapshot(document: KnowledgeDocument) -> tuple:
    """Pin immutable authorization and storage identity across a read attempt."""
    values = []
    for field in _CONTENT_FIELDS:
        value = getattr(document, field)
        if field in {"effective_from", "expires_at"}:
            value = _utc(value)
        elif field == "allowed_purposes":
            value = tuple(value or ())
        values.append(value)
    return tuple(values)


def phase0_read_is_current(
    db: Session, document: KnowledgeDocument, *, tenant_id: str,
    user_id: str | None, purpose: str, agent_id: str | None,
    snapshot: tuple | None = None,
) -> bool:
    """Revalidate the physical version and current membership before/after IO.

    Callers supply server-resolved identities, never request-body grants.
    Missing data or storage/database failure cannot turn into ALLOW.
    """
    if not tenant_id or not user_id or purpose not in {"chat", "team", "realtime"}:
        return False
    try:
        expected = phase0_read_snapshot(document) if snapshot is None else snapshot
        if phase0_read_snapshot(document) != expected:
            return False
        with db.no_autoflush:
            row = db.execute(select(*(getattr(KnowledgeDocument, field) for field in _CONTENT_FIELDS))
                             .where(KnowledgeDocument.id == document.id)).one_or_none()
            if row is None or phase0_read_snapshot(row) != expected:
                return False
            if not db.scalar(select(Membership.id).where(
                Membership.tenant_id == tenant_id, Membership.user_id == user_id,
                Membership.active.is_(True),
            )):
                return False
        if not may_consume_without_document_grants(row.classification) or row.status != "ACTIVE":
            return False
        now = datetime.now(timezone.utc)
        effective, expires = _utc(row.effective_from), _utc(row.expires_at)
        if (effective is not None and effective > now) or (expires is not None and expires <= now):
            return False
        if purpose not in {str(item).strip().lower() for item in (row.allowed_purposes or [])}:
            return False
        if row.agent_id and row.agent_id != agent_id:
            return False
        if row.scope == "PLATFORM":
            return row.tenant_id is None and row.owner_user_id is None
        if row.tenant_id != tenant_id:
            return False
        if row.scope == "PERSONAL":
            return row.owner_user_id == user_id
        return row.scope == "INSTITUTIONAL" and row.owner_user_id is None
    except Exception:
        # Deliberately no last-known-allow and no sensitive logging.
        return False

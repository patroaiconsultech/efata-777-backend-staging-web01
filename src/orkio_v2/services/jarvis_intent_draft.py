"""DG04 isolated proposal builder; not a route, permission check or mission writer.

Only server-verified identity/session facts may be passed by a future caller.
No external calls, persistence, risk classification or approval are performed.
"""
from dataclasses import dataclass
import hashlib
import json
from typing import Literal


@dataclass(frozen=True, slots=True)
class SessionBinding:
    tenant_id: str
    user_id: str
    thread_id: str
    session_id: str


@dataclass(frozen=True, slots=True)
class VoiceCommandDraft:
    binding: SessionBinding
    request_key: str
    content_digest: str
    transcript: str
    source: Literal["voice", "text"]
    status: Literal["proposal_only"] = "proposal_only"
    human_approval_required: Literal[True] = True
    execution_allowed: Literal[False] = False


def _digest(values: list[str]) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("JARVIS_INVALID_IDENTIFIER")
    return value


def build_draft(*, authenticated: SessionBinding, session_owner: SessionBinding,
                turn_id: str, transcript: str, source: Literal["voice", "text"],
                final: bool, session_active: bool) -> VoiceCommandDraft:
    """Create a non-executable draft from a final, bound turn.

    Binding and activity are inputs from a trusted caller, not verified here.
    A persistent downstream authority must check freshness, revocation, dedupe
    and content-digest conflicts before any mission request can be accepted.
    """
    if not isinstance(authenticated, SessionBinding) or not isinstance(session_owner, SessionBinding):
        raise ValueError("JARVIS_SESSION_BINDING_REQUIRED")
    ids = [_identifier(getattr(authenticated, field)) for field in ("tenant_id", "user_id", "thread_id", "session_id")]
    if authenticated != session_owner or session_active is not True:
        raise ValueError("JARVIS_SESSION_NOT_AUTHORIZED")
    if final is not True:
        raise ValueError("JARVIS_FINAL_TURN_REQUIRED")
    if source not in ("voice", "text"):
        raise ValueError("JARVIS_INVALID_SOURCE")
    if not isinstance(transcript, str) or len(transcript) > 100000 or not transcript.strip():
        raise ValueError("JARVIS_INVALID_TRANSCRIPT")
    transcript = transcript.strip()
    key = _digest(["jarvis-draft-v1", *ids, _identifier(turn_id)])
    return VoiceCommandDraft(authenticated, key, _digest([source, transcript]), transcript, source)

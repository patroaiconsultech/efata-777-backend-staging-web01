"""DG01 read-only port. The server supplies the index, current grant and review pin."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from typing import Literal

from .code_awareness import Citation, CodeIndex, Grant


@dataclass(frozen=True, slots=True)
class SourceContext:
    tenant: str
    citation: Citation
    manifest_sha256: str
    schema: Literal["CodeSourceProvenance.v1"] = "CodeSourceProvenance.v1"


def resolve_context(
    index: CodeIndex, grant: Grant | None, *, reviewed_manifest_sha256: str,
    manifest: bytes,
) -> SourceContext | None:
    """Resolve one immutable review record. None uniformly denotes NOT_PROVEN.

    The review pin must come from server configuration for the requested context.
    Only a citation from the server index crosses the consumer boundary.
    """
    if grant is None or grant.tenant != index.tenant or len(manifest) > 4096:
        return None
    digest = sha256(manifest).hexdigest()
    if digest != reviewed_manifest_sha256:
        return None
    try:
        record = json.loads(manifest)
    except (ValueError, RecursionError):
        return None
    if type(record) is not dict or set(record) != {"path", "symbol", "sha256"}:
        return None
    if not all(type(value) is str for value in record.values()):
        return None
    # Require one canonical representation, excluding duplicate keys and hidden fields.
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    if canonical != manifest or not re.fullmatch(r"[A-Za-z_]\w{0,127}", record["symbol"], re.ASCII):
        return None
    if not re.fullmatch(r"src/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py", record["path"]):
        return None
    hits = [hit for hit in index.lookup(record["symbol"], grant)
            if hit.path == record["path"] and hit.sha256 == record["sha256"]]
    if len(hits) != 1:
        return None
    return SourceContext(index.tenant, hits[0], digest)

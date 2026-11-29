"""EFATA-DG01. Offline evidence for trusted, immutable staging exports."""
import ast
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from .architecture_indexer import build_architecture_index


@dataclass(frozen=True)
class Citation:
    repository: str
    commit: str
    path: str
    sha256: str
    first_line: int
    last_line: int


@dataclass(frozen=True)
class Grant:
    """Issued by the server, never constructed from the query payload."""
    tenant: str
    user: str
    repository: str
    commit: str
    paths: frozenset[str]


@lru_cache(maxsize=512)
def _symbols(path: str, content: bytes):
    """Only structural names reach the caller. Never interpret repository prose."""
    if path.endswith('.py'):
        tree = ast.parse(content)
        return tuple((node.name, node.lineno, node.end_lineno)
                     for node in ast.walk(tree)
                     if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)))
    # TS/TSX files have file-level citations only, pending a TypeScript parser.
    return (('<file>', 1, max(1, len(content.splitlines()))),)


@dataclass(frozen=True)
class CodeIndex:
    tenant: str
    repository: str
    commit: str
    entries: Mapping

    @classmethod
    def build(cls, root: Path, tenant: str, repository: str, commit: str,
              expected: Mapping[str, str]):
        """The caller supplies the verified manifest and its associated Git commit."""
        import re
        if not tenant or not repository or not re.fullmatch('[0-9a-f]{40}', commit):
            raise ValueError('invalid source identity')
        index = build_architecture_index(root, prefixes=('src',),
                                         suffixes=frozenset({'.py', '.ts', '.tsx'}))
        entries = {}
        for item in index.files:
            data = (root / item.path).read_bytes()
            digest = sha256(data).hexdigest()
            if digest != expected.get(item.path) or digest != item.sha256:
                raise ValueError('unverified file')
            for name, start, end in _symbols(item.path, data):
                entries.setdefault(name, []).append(
                    Citation(repository, commit, item.path, digest, start, end))
        return cls(tenant, repository, commit,
                   MappingProxyType({k: tuple(v) for k, v in entries.items()}))

    def lookup(self, name: str, grant: Grant | None):
        """Empty means NOT_PROVEN for both missing and unauthorized sources."""
        if (grant is None or not grant.user.strip() or grant.tenant != self.tenant
                or grant.repository != self.repository or grant.commit != self.commit):
            return ()
        return tuple(hit for hit in self.entries.get(name, ()) if hit.path in grant.paths)

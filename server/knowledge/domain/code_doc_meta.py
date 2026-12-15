"""The `loom_code_doc` object a document drafted from code carries in its metadata: what
it was drafted from, so a redraft can tell whether anything changed and whether people
edited the text since. Publishing copies a draft's metadata to the document. Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

META_KEY = "loom_code_doc"
PURPOSE_LINE_CHARS_MAX = 200  # not a setting: the index page's line for a module

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX12 = re.compile(r"[0-9a-f]{12}")


@dataclass(frozen=True, slots=True)
class CodeDocMeta:
    digest: str  # 64 hex: the digest of everything the text was drafted from
    commit: str  # 12 hex: the indexed head the draft was built at
    drafted_sha256: str  # 64 hex: sha256_document_text(f"{title}\n{content}") as drafted
    paths: tuple[str, ...]  # the scope it covers; "/" for the repository root
    tree_root: str  # "" for a call on one path; the tree call's scope otherwise
    purpose: str  # the first purpose sentence without its citation; "" for none


def meta_of(metadata: object) -> CodeDocMeta | None:
    """The `loom_code_doc` object of a draft's or a document's metadata; None when absent
    or malformed (a field of the wrong type, `digest` or `drafted_sha256` not 64 lower
    hex, `commit` not 12 lower hex, `paths` empty). A malformed object reads as absent: a
    person's edit that kept a broken copy is then treated as text people wrote."""
    raw = metadata.get(META_KEY) if isinstance(metadata, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    digest, commit, sha, paths = (
        raw.get(k) for k in ("digest", "commit", "drafted_sha256", "paths")
    )
    if not (
        isinstance(digest, str)
        and _HEX64.fullmatch(digest)
        and isinstance(commit, str)
        and _HEX12.fullmatch(commit)
        and isinstance(sha, str)
        and _HEX64.fullmatch(sha)
        and isinstance(paths, list)
        and paths
        and all(isinstance(p, str) for p in paths)
    ):
        return None

    def text(key: str) -> str:
        value = raw.get(key)
        return value if isinstance(value, str) else ""

    return CodeDocMeta(
        digest=digest,
        commit=commit,
        drafted_sha256=sha,
        paths=tuple(paths),
        tree_root=text("tree_root"),
        purpose=text("purpose")[:PURPOSE_LINE_CHARS_MAX],
    )


def meta_json(m: CodeDocMeta) -> dict[str, Any]:
    """`{META_KEY: {...}}` with `paths` as a list, for a write's `metadata`."""
    return {
        META_KEY: {
            "digest": m.digest,
            "commit": m.commit,
            "drafted_sha256": m.drafted_sha256,
            "paths": list(m.paths),
            "tree_root": m.tree_root,
            "purpose": m.purpose,
        }
    }

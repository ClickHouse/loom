"""Evidence for reusing declaration metadata after a parse kept older symbol rows."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from server.code.app.index.pr_overlay import TYPE_KINDS
from server.code.domain.extract.treesitter import ParsedFile
from server.code.store.index.symbols import FUNCTION_KINDS

KINDS = FUNCTION_KINDS + TYPE_KINDS
MAX_ROWS = 8192  # not a setting: maximum raw declarations in a listing across both tiers
type _Entry = tuple[str, str, str, str, int, int]


def _digest(path: str, commit: str, blob_sha: str, entries: list[_Entry]) -> str:
    data = (1, path, commit, blob_sha, sorted(entries))
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def parsed(pf: ParsedFile, commit: str, blob_sha: str) -> str:
    """Cover exactly what the listing exposes, plus each parser symbol's identity."""
    if len(pf.symbols) > MAX_ROWS:
        return ""
    entries = [
        (s.id, s.qualified_name, s.name, s.kind, s.start_line, s.end_line)
        for s in pf.symbols
        if s.kind in KINDS
    ]
    # A storage key can collapse overloads. Keep the ordinary revision checks in that case.
    if not entries or len({e[:2] for e in entries}) != len(entries):
        return ""
    return _digest(pf.path, commit, blob_sha, entries)


def matches(file: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """Check the whole parser set before merging it with compiler spans."""
    expected = file.get("declaration_digest")
    blob_sha = file.get("blob_sha", "")
    if (
        not isinstance(expected, str)
        or not expected
        or len(rows) > MAX_ROWS
        or not re.fullmatch("(?!0{40})[0-9a-f]{40}", blob_sha)
    ):
        return False
    entries = [
        (r["symbol_id"], r["qualified_name"], r["name"], r["kind"], r["start_line"], r["end_line"])
        for r in rows
        if r["tier"] == "treesitter"
    ]
    return expected == _digest(file["path"], file["indexed_commit"], blob_sha, entries)

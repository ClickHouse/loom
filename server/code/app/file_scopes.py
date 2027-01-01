"""Positive evidence of lexical ownership in an optional file listing."""

from __future__ import annotations

from collections import Counter
from typing import Any

from server.code.domain.extract.lang_typescript_locals import MAX_LOCAL_DEPTH
from server.code.domain.index.test_gate import is_test_path

type Row = dict[str, Any]
type Rows = dict[str, list[Row]]


def eligible(file: Row) -> bool:
    return file.get("lang") in ("javascript", "typescript") and not is_test_path(file["path"])


def partition(rows: Rows) -> tuple[Rows, Rows]:
    """Ordinary declaration digests and graph endpoints exclude private helpers."""
    declarations = rows.copy()
    nested: Rows = {}
    for path, group in rows.items():
        local = [r for r in group if r["kind"] == "local_function"]
        if local:
            nested[path] = local
            declarations[path] = [r for r in group if r["kind"] != "local_function"]
    return declarations, nested


def _current(file: Row, row: Row) -> bool:
    return bool(
        row["tier"] == "treesitter"
        and row["path"] == file["path"]
        and row["indexed_commit"] == file["indexed_commit"]
    )


def _positions(file: Row, rows: list[Row], nested: list[Row]) -> list[list[Any]] | None:
    current = {
        (r["qualified_name"], r["start_line"], r["end_line"])
        for r in rows
        if r["kind"] == "function" and _current(file, r)
    }
    declarations = file["declarations"]
    counts = Counter(d["qualified_name"] for d in declarations)
    owners = {
        d["qualified_name"]: i
        for i, d in enumerate(declarations)
        if d["tier"] == "treesitter"
        and counts[d["qualified_name"]] == 1
        and (d["qualified_name"], d["start_line"], d["end_line"]) in current
    }
    result = []
    for row in nested:
        qualified = row["qualified_name"]
        if (
            not _current(file, row)
            or not 0 < len(qualified) <= 2048
            or counts[qualified]
            or row["name"] != "::".join(qualified.rsplit("::", 2)[-2:])
        ):
            return None
        counts[qualified] += 1
        # A method of a returned object can occur between owner and helper.
        parent, _, relative = qualified.rpartition("::")
        for _ in range(MAX_LOCAL_DEPTH):
            if not parent or parent in owners:
                break
            parent, _, key = parent.rpartition("::")
            relative = key + "::" + relative
        if parent not in owners or not all(
            s.replace("$", "_").isidentifier() for s in relative.split("::")
        ):
            return None
        i = owners[parent]
        owner = declarations[i]
        start, end = row["start_line"], row["end_line"]
        if not owner["start_line"] <= start <= end <= owner["end_line"]:
            return None
        result.append([i, relative, start, end])
    return result


def with_scopes(files: list[Row], rows: Rows, nested: Rows) -> list[Row] | None:
    """Bind owner positions to this projection. A partial set could hide a rival."""
    if not nested:
        return None
    scopes: dict[str, list[list[Any]]] = {}
    for file in files:
        path = file["path"]
        if path in nested and eligible(file):
            positions = _positions(file, rows.get(path, []), nested[path])
            if positions is None:
                return None
            scopes[path] = positions
    total = sum(map(len, scopes.values()))
    if not total:
        return None
    # A count across the reply detects missing sections without an empty list per file.
    return [
        {**file, "local_functions": {"total": total, "spans": scopes[file["path"]]}}
        if file["path"] in scopes
        else file
        for file in files
    ]

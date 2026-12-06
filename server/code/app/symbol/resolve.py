"""Symbol lookup shared by every structural op: a name, a symbol id or a
`path:line` to definition rows, the near misses of a name that resolved nothing, and
the chunk body and file row of a definition.
"""

from __future__ import annotations

import logging
import re
from difflib import get_close_matches
from typing import Any

from server.code.api.models_common import _safe_path
from server.code.app.common import repo_relative
from server.code.app.index import symbol_forms
from server.code.domain.symbol_body import complete_source_span
from server.code.store.index import CodeRepo
from server.embedding.embedder import served_model_label
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


async def _resolve_symbols(
    repo: CodeRepo, org: str, ns: str, *, symbol_id: str, name: str
) -> list[dict[str, Any]]:
    if symbol_id:
        return await repo.symbols_by_ids(org, ns, [symbol_id])
    loc = _parse_location(name)
    if loc:
        # `path:line` — the innermost function containing the line, the
        # shape a grep hit or a review comment arrives in.
        return await _symbols_at_location(repo, org, ns, *loc)
    file_symbol = _parse_file_symbol(name)
    if file_symbol:
        path, local = file_symbol
        rows = await _file_symbol_rows(repo, org, ns, path=path, local=local, written=name)
        return symbol_forms.mark(rows, "file_symbol")
    if name:
        rows = await repo.symbols_by_name(org, ns, name)
        if rows:
            return rows
        # An over-qualified form (`(anonymous namespace)::` segments, a namespace the
        # definition does not carry) binds when exactly one definition fits; the rows
        # carry `resolved_by`.
        rows, resolved_by = await symbol_forms.resolve_tolerant(repo, org, ns, name)
        return symbol_forms.mark(rows, resolved_by)
    return []


async def _file_symbol_rows(
    repo: CodeRepo, org: str, ns: str, *, path: str, local: str, written: str
) -> list[dict[str, Any]]:
    rows = await repo.symbols_by_name(org, ns, local, path=path)
    anchored = written.strip().replace("\\", "/").startswith(("/", "./"))
    if rows or anchored or "/" not in path or not _safe_path(path):
        return rows
    # A live exact path still constrains the lookup when it lacks the symbol.
    if await repo.file_rows_for_paths(org, ns, [path]):
        return []
    matches = (await repo.paths_by_suffix(org, ns, [path], limit=2)).get(path, [])
    if len(matches) != 1:
        return []
    return await repo.symbols_by_name(org, ns, local, path=matches[0])


def _parse_location(name: str) -> tuple[str, int] | None:
    """`src/Foo.cpp:123` -> ("src/Foo.cpp", 123); None for a symbol name.
    Requires a file extension so `ns::f` and `Foo:12`-style names never
    parse as locations."""
    m = _FILE_LINE.match(repo_relative(name))
    if not m:
        return None
    return m.group("path"), int(m.group("line"))


def _parse_file_symbol(name: str) -> tuple[str, str] | None:
    """An explicit filename constrains a named definition; namespace separators do not."""
    match = _FILE_SYMBOL.match(repo_relative(name))
    if not match:
        return None
    return match.group("path"), match.group("name")


def _containing(rows: list[dict[str, Any]], line: int) -> list[dict[str, Any]]:
    """The rows whose span contains `line`, tightest first (a lambda's enclosing function
    beats the file-level one); ties keep their input order. A single-line span (scip) only
    contains its own line."""
    inside = [
        r for r in rows if int(r.get("start_line") or 0) <= line <= int(r.get("end_line") or 0)
    ]
    return sorted(inside, key=lambda r: int(r.get("end_line") or 0) - int(r.get("start_line") or 0))


def _innermost(rows: list[dict[str, Any]], line: int) -> dict[str, Any] | None:
    """The tightest span containing `line`, None when none does."""
    inside = _containing(rows, line)
    return inside[0] if inside else None


async def _symbols_at_location(
    repo: CodeRepo, org: str, ns: str, path: str, line: int
) -> list[dict[str, Any]]:
    """Innermost function span containing `path:line` (a lambda's enclosing
    function, not the file), plus the compiler row for the same name when
    the span came from tree-sitter: scip-clang emits single-line spans, so
    line containment finds the tree-sitter row, and the scip row is what
    carries edges and the tier the caller wants to see."""
    rows = await repo.functions_for_paths(org, ns, [path], limit=2000, with_revision=True)
    picked = _containing(rows, line)[:2]
    out: list[dict[str, Any]] = list(picked)
    seen = {str(r["symbol_id"]) for r in out}
    for r in picked:
        for s in await repo.symbols_by_name(org, ns, str(r["qualified_name"]), limit=4):
            if str(s["symbol_id"]) not in seen:
                seen.add(str(s["symbol_id"]))
                out.append(s)
    return out


async def _functions_near(
    repo: CodeRepo, org: str, ns: str, path: str, line: int, *, limit: int = 10
) -> list[dict[str, Any]]:
    """Functions in `path` ordered by distance to `line` — the candidates
    for a path:line lookup that landed at file scope."""
    rows = await repo.functions_for_paths(org, ns, [path], limit=2000)

    def dist(r: dict[str, Any]) -> int:
        lo, hi = int(r.get("start_line") or 0), int(r.get("end_line") or 0)
        return 0 if lo <= line <= hi else min(abs(line - lo), abs(line - hi))

    return sorted(rows, key=dist)[:limit]


def _near_outline_names(
    outline: list[dict[str, Any]], name: str, *, limit: int
) -> list[dict[str, Any]]:
    query = re.split(r"::|\.", name.casefold())
    by_name: dict[str, dict[str, dict[str, Any]]] = {}
    for row in outline:
        qualified = str(row["qualified_name"])
        suffix = re.split(r"::|\.", qualified.casefold())[-len(query) :]
        key = "::".join(suffix)
        by_name.setdefault(key, {}).setdefault(qualified, row)
    matched = get_close_matches("::".join(query), by_name, n=limit)
    return [row for key in matched for row in by_name[key].values()][:limit]


async def near_misses(
    repo: CodeRepo, org: str, ns: str, name: str, *, fallback: str = "", limit: int = 10
) -> list[dict[str, Any]]:
    """Suggest declarations related to the missed name or source line."""
    loc = _parse_location(name)
    file_symbol = _parse_file_symbol(name)
    if loc:
        fuzzy = await _functions_near(repo, org, ns, *loc)
    elif file_symbol:
        path, local = file_symbol
        needle = local.split("::")[-1].rsplit(".", 1)[-1]
        fuzzy = await repo.symbols_fuzzy(org, ns, needle or fallback, path=path, limit=limit)
        if not fuzzy and needle:
            # A guessed or mistyped name can miss substring search. The file the
            # caller provided bounds the recovery to its own declarations.
            outline = await repo.outline_for_path(org, ns, path)
            fuzzy = _near_outline_names(outline, local, limit=limit)
    else:
        fuzzy = await repo.symbols_fuzzy(org, ns, name.split("::")[-1] or fallback)
    return [
        {
            "qualified_name": str(r["qualified_name"]),
            "path": str(r["path"]),
            "kind": str(r.get("kind") or "function"),
            "tier": str(r["tier"]),
            "start_line": int(r.get("start_line") or 0),
            "end_line": int(r.get("end_line") or 0),
        }
        for r in fuzzy[:limit]
    ]


async def symbol_body(
    repo: CodeRepo,
    org: str,
    ns: str,
    sym: dict[str, Any],
    *,
    model: str | None = None,
    expected_commit: str | None = None,
) -> str:
    """The whole retained definition, or no body when completeness is not established."""
    path = str(sym["path"])
    start, end = int(sym.get("start_line") or 0), int(sym.get("end_line") or 0)
    if start <= 0 or end < start:
        return ""
    # Hydration reads the configured label's retained text, without constructing a
    # provider or letting missing credentials select another model's chunks.
    if model is None:
        if not settings.embedding_model:
            return ""
        model = served_model_label(settings.embedding_model)
    owner = None
    if (
        expected_commit is not None
        and _indexed_commit(sym.get("_extent_commit")) != expected_commit
    ):
        owner = [str(sym["symbol_id"]), *(sym.get("_tier_ids") or [])]
    if expected_commit is None:
        rows = await repo.source_chunks_for_span(org, ns, path, start, end, model)
    else:
        rows = await repo.source_chunks_for_span(
            org, ns, path, start, end, model, with_revision=True, owner=owner
        )
    if len(rows) > 400:
        return ""
    if expected_commit is not None:
        rows = (
            _owned_span_rows(rows, owner, start, end, expected_commit)
            if owner is not None
            else [
                row for row in rows if _indexed_commit(row.get("indexed_commit")) == expected_commit
            ]
        )
    # A one-line Python def may be the last line of its own decorated function
    # chunk. A mere compiler location inside a different unit still proves no body.
    own_declaration = (
        start == end
        and path.lower().endswith((".py", ".pyi", ".pyw"))
        and (
            len(rows) == 1
            and rows[0].get("kind") == "function"
            and int(rows[0]["end_line"]) == end
            and (
                str(sym.get("symbol_id") or "") in (rows[0].get("symbol_ids") or [])
                or bool(rows[0].get("scope") and rows[0]["scope"] == sym.get("qualified_name"))
            )
        )
    )
    return complete_source_span(rows, start, end, max_chars=0, own_declaration=own_declaration)


def _indexed_commit(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", "replace").rstrip("\0")
    return str(value or "").rstrip("\0")


def _owned_span_rows(
    rows: list[dict[str, Any]], owner: list[str], start: int, end: int, revision: str
) -> list[dict[str, Any]]:
    """An unchanged symbol can predate the newly indexed text it still describes."""
    owned = [
        row
        for row in rows
        if row.get("kind") == "function" and set(row.get("symbol_ids") or []).intersection(owner)
    ]
    if (
        not owned
        or any(_indexed_commit(row.get("indexed_commit")) != revision for row in owned)
        or min(int(row["start_line"]) for row in owned) != start
        or max(int(row["end_line"]) for row in owned) != end
    ):
        return []
    return owned


async def _file_row(repo: CodeRepo, org: str, ns: str, path: str) -> dict[str, Any] | None:
    """The live `code_files` row for `path`, None when the index holds none. Fail-open to
    None: a failed read may only lower a verdict (to `not_covered`), never raise it."""
    try:
        rows = await repo.live_files_for_path(org, ns, path)
    except Exception as e:  # noqa: BLE001 — a failed read only lowers the verdict
        degradations.partial("code_index", "file_row_unread", e)
        logger.debug("file-row read skipped: %s", e)
        return None
    return rows[0] if rows else None


def _seed_ids_of(seeds: list[dict[str, Any]]) -> list[str]:
    """A definition both tiers hold seeds the walk under BOTH ids (`tier_ids`, carried by
    `_prefer_scip`'s collapse): the parser's edges point at the parser id, the compiler's
    at its own."""
    return list(
        dict.fromkeys(str(sid) for r in seeds for sid in (r.get("tier_ids") or [r["symbol_id"]]))
    )


_FILE_SYMBOL = re.compile(r"^(?P<path>[\w./+-]+\.[A-Za-z0-9]+):(?P<name>[A-Za-z_~].*)$")
_FILE_LINE = re.compile(r"^(?P<path>[\w./+-]+\.[A-Za-z0-9]+):(?P<line>\d+)$")

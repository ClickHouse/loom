"""Declarations for a complete code.files listing at one published head."""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from starlette.exceptions import HTTPException

from server.auth import reach
from server.code.api.models_common import _safe_path
from server.code.api.models_grep import CodeFilesOutput
from server.code.app import file_links, file_scopes
from server.code.app.index import declaration_digest
from server.code.app.index.denylist import under_prefixes
from server.code.app.symbol.coverage import repair_state
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.units import reply_chars, text_block_chars
from server.code.store.index import CodeRepo
from server.core.ch_errors import TOO_MANY_BYTES_CODE, TOO_MANY_ROWS_CODE, error_code
from server.core.read_envelope import PAGE_MARGIN_CHARS, current_budget
from server.observability import degradations

# Bound both the raw rows of both tiers and the whole serialized file list. Past either, the
# listing answers its paths without declarations.
_MAX_BYTES = 2 << 20  # not a setting: the reply a listing with declarations may reach
_FIELDS = ("kind", "qualified_name", "name", "start_line", "end_line", "tier")
_COMMIT = re.compile("(?!0{40})[0-9a-f]{40}")
type Row = dict[str, Any]


class Listing(NamedTuple):
    plain: list[Row]
    head: str
    linked: list[Row] | None
    scoped: list[Row] | None


async def generation(repo: CodeRepo, org: str, ns: str) -> int:
    """Include name-table repairs and compiler updates at the same head."""
    try:
        return await repo.state_generation(org, ns)
    except Exception as exc:  # noqa: BLE001 — optional declarations cannot prevent a file listing
        degradations.partial("code_index", "declarations_unread", exc)
        return 0


def _declarations(file: Row, rows: list[Row]) -> list[Row] | None:
    """Keep one span per declaration. A compiler can record only the first line
    of a body the parser measured. Conflicting body extents have no safe winner."""
    retained = bool(file.get("declaration_digest"))
    if retained and not declaration_digest.matches(file, rows):
        return None
    spans: dict[tuple[str, int], Row] = {}
    seen: set[tuple[str, int, str]] = set()
    for row in rows:
        start, end = row["start_line"], row["end_line"]
        if (
            row["path"] != file["path"]
            or (
                row["indexed_commit"] != file["indexed_commit"]
                and not (
                    retained
                    and row["tier"] == "treesitter"
                    and _COMMIT.fullmatch(row["indexed_commit"])
                )
            )
            or not 1 <= start <= end <= file["loc"]
            or not row["qualified_name"]
            or not row["name"]
            or row["kind"] not in declaration_digest.KINDS
            or row["tier"] not in ("treesitter", "scip")
        ):
            return None
        key = row["qualified_name"], start
        # A preferred compiler row can hide two one-line parser overloads.
        identity = (*key, row["tier"])
        if identity in seen:
            return None
        seen.add(identity)
        old = spans.get(key)
        if old is not None:
            if (
                old["kind"] != row["kind"]
                or old["name"] != row["name"]
                or (start < min(old["end_line"], end) and old["end_line"] != end)
            ):
                return None
            if old["end_line"] > end or (old["end_line"] == end and old["tier"] == "scip"):
                continue
        spans[key] = {field: row[field] for field in _FIELDS}
    return list(spans.values())


async def _outline(
    repo: CodeRepo, org: str, ns: str, paths: list[str], *, with_scopes: bool
) -> tuple[file_scopes.Rows, str]:
    async def read(kinds: tuple[str, ...]) -> tuple[file_scopes.Rows, str]:
        return await repo.outline_rows_for_paths(
            org,
            ns,
            paths,
            kinds=kinds,
            max_rows=declaration_digest.MAX_ROWS + 1,
            with_revision=True,
        )

    if with_scopes:
        try:
            rows, capped = await read((*declaration_digest.KINDS, "local_function"))
            if not capped:
                return rows, ""
        except (PermissionError, HTTPException):
            raise
        except Exception as exc:  # Retry only when the extra rows can crowd out the listing.
            if error_code(exc) not in (TOO_MANY_BYTES_CODE, TOO_MANY_ROWS_CODE):
                raise
    return await read(declaration_digest.KINDS)


async def _listing(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    before: int,
    *,
    include_links: bool,
    started: float | None,
) -> Listing | None:
    cfg = repo_for_namespace(org, ns)
    prefixes = cfg.path_prefixes if cfg else ()
    paths = [f["path"] for f in files]
    if any(not _safe_path(p) or "\0" in p or not under_prefixes(prefixes, p) for p in paths):
        return None
    with_scopes = include_links and any(file_scopes.eligible(file) for file in files)
    rows, capped = await _outline(repo, org, ns, paths, with_scopes=with_scopes)
    if capped or not rows.keys() <= set(paths):
        return None
    rows, nested = file_scopes.partition(rows) if with_scopes else (rows, {})
    compiler = [p for p, group in rows.items() if any(r["tier"] == "scip" for r in group)]
    if compiler and await repo.scip_stale_paths(org, ns, compiler):
        return None
    # An unchanged file can keep an earlier parsing commit when the repository advances.
    current = await repo.file_rows_for_paths(org, ns, paths, with_declarations=True)
    result = []
    for file in files:
        path = file["path"]
        live = current.get(path)
        if (
            not live
            or live["index_error"]
            or not _COMMIT.fullmatch(file["indexed_commit"])
            or live["indexed_commit"] != file["indexed_commit"]
            or live["loc"] != file["loc"]
        ):
            return None
        declarations = _declarations({**live, "path": path}, rows.get(path, []))
        if declarations is None:
            return None
        result.append({**file, "declarations": declarations})
    linked = (
        await file_links.linked_files(repo, org, ns, result, rows, started=started)
        if include_links
        else None
    )
    head, gap = await repair_state(repo, org, ns, with_head=True)
    if gap or not _COMMIT.fullmatch(head) or before != await repo.state_generation(org, ns):
        return None
    scoped = file_scopes.with_scopes(linked or result, rows, nested)
    return Listing(result, head, linked, scoped)


async def listing(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    before: int,
    *,
    include_links: bool,
    started: float | None = None,
) -> Listing | None:
    try:
        # A failed reference lookup does not affect the declaration reads.
        with degradations.unit():
            result = await _listing(
                repo, org, ns, files, before, include_links=include_links, started=started
            )
            return result if degradations.keepable() else None
    except (PermissionError, HTTPException):
        raise
    except Exception as exc:  # noqa: BLE001 — a failed declaration read leaves the paths available
        degradations.partial("code_index", "declarations_unread", exc)
        return None


def complete(out: CodeFilesOutput, head: str) -> bool:
    """Leave the listing alone if the transport would have to cut its declarations."""
    if (
        out.as_of.get("commit") != head
        or out.as_of.get("status") != "fresh"
        or out.as_of.get("stale") is not False
        or out.as_of.get("failing_tiers")
    ):
        return False
    budget = current_budget()
    payload = out.model_dump(mode="json")
    # The transport echoes the bound audience after the handler returns.
    payload.update(reach.sent_argument())
    if reply_chars(payload) > _MAX_BYTES:
        return False
    if budget.chars is None:
        return True
    # MCP can add a mentor hint after the handler returns.
    margin = PAGE_MARGIN_CHARS if budget.fences_copied_text else 0
    return text_block_chars(budget.as_sent(payload), budget) + margin <= budget.chars

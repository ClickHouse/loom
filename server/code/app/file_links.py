"""Cross-file calls and inheritance witnessed by the parser in one declaration listing.

Links are positive observations. An absent link cannot rule out a dependency.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from itertools import batched
from math import ceil
from typing import Any, NamedTuple

from starlette.exceptions import HTTPException

from server.code.app.common import optional_read_scale
from server.code.app.index.pr_overlay import TYPE_KINDS
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.resolve import _indexed_commit
from server.code.domain.index.test_gate import is_test_path
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.core import ch, request_work
from server.core.ch_errors import timed_out
from server.embedding.embedder import served_model_label
from server.observability import budgets, degradations
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS

_MAX_READS = 8  # not a setting: edge and owner reads together, including retries
_MAX_SYMBOLS = (_MAX_READS - 1) * EDGE_READ_IDS_MAX
_MAX_SITES = 4096  # not a setting: total rows across both tiers, before deduplication
_STATEMENT_S = 0.1  # not a setting: a single read cannot spend both passes' time
_SECONDS = 0.2  # not a setting: upper bound across all batches and retries
_RESERVE_S = 0.1  # not a setting: leave time to check publication and fit the reply
type Row = dict[str, Any]
type Link = tuple[int, int, int, str]


class _Node(NamedTuple):
    file: int
    declaration: int
    row: Row


class _ReadLimit(TimeoutError):
    """No more read attempts fit, even when time remains."""


def _read_budget(started: float | None) -> _ReadBudget:
    now = time.monotonic()
    spent = max(request_work.age_s(), now - started if started is not None else 0.0)
    target = budgets.effective_budget_ms("code.files", OP_BUDGETS_P99_MS["code.files"]) / 1000
    scale = optional_read_scale()
    # Keep the single-statement floor fixed when the listing used the spare time.
    allowance = min(_SECONDS * scale, max(_STATEMENT_S, target - spent - _RESERVE_S))
    return _ReadBudget(now + allowance, min(_STATEMENT_S * scale, allowance))


@dataclass
class _ReadBudget:
    deadline: float
    statement_s: float
    left: int = _MAX_READS
    reserved: int = 1  # Even a single link needs an owner read.

    def charge(self) -> None:
        if self.left <= self.reserved:
            raise _ReadLimit
        if time.monotonic() >= self.deadline:
            raise TimeoutError
        self.left -= 1


def _nodes(files: list[Row], rows: dict[str, list[Row]]) -> dict[str, _Node]:
    nodes: dict[str, _Node] = {}
    tied: dict[str, _Node] = {}
    seen: set[str] = set()
    for i, file in enumerate(files):
        test = is_test_path(file["path"])
        positions = {
            (r["qualified_name"], r["start_line"], r["end_line"]): j
            for j, r in enumerate(file["declarations"])
        }
        for row in rows.get(file["path"], ()):
            if row["tier"] != "treesitter":
                continue
            # A compiler row may have replaced another parser owner of the same ID.
            sid = row.get("symbol_id")
            if not sid or sid in seen:
                return {}
            seen.add(sid)
            # A current declaration does not certify a call site at an older revision.
            if row["indexed_commit"] != file["indexed_commit"]:
                continue
            j = positions.get((row["qualified_name"], row["start_line"], row["end_line"]))
            if j is not None and not test:
                # The listing has already checked name, kind, path and revision.
                dest = tied if file["declarations"][j]["tier"] == "scip" else nodes
                dest[sid] = _Node(i, j, row)
    # Optional ties must leave enough reads to verify every node.
    if len(nodes) + len(tied) <= min(_MAX_SYMBOLS, _MAX_READS // 2 * EDGE_READ_IDS_MAX):
        nodes.update(tied)
    return nodes


async def _verified_owners(
    repo: CodeRepo, org: str, ns: str, nodes: dict[str, _Node], endpoints: set[str]
) -> set[str]:
    # Look beyond the symbol table even for a full listing. Two platform
    # files can share a declaration ID, leaving only one row in that table.
    model = served_model_label(settings.embedding_model)
    verified: set[str] = set()
    for ids in batched(sorted(endpoints), EDGE_READ_IDS_MAX):
        rows = await repo.chunk_tag_owners(org, ns, list(ids), model)
        # Local functions can be part of an outer chunk with no separate
        # tag. Keep unrelated pairs that have both witnesses.
        present = {r["symbol_id"] for r in rows}
        if len(rows) != len(present) or not present.issubset(ids):
            return set()
        for row in rows:
            expected = nodes[row["symbol_id"]].row
            if (
                row["path"] != expected["path"]
                or _indexed_commit(row["indexed_commit"]) != expected["indexed_commit"]
            ):
                return set()
        verified.update(present)
    return verified


async def _read(
    repo: CodeRepo, org: str, ns: str, nodes: dict[str, _Node], budget: _ReadBudget
) -> dict[int, set[Link]] | None:
    observations: set[tuple[str, str, str]] = set()
    disputed: set[str] = set()
    remaining = _MAX_SITES
    # Adjacent source IDs share granules of the by_from projection.
    sources = sorted(nodes) if len(nodes) > EDGE_READ_IDS_MAX else nodes
    for ids in batched(sources, EDGE_READ_IDS_MAX):
        edges = await repo.edges_for_symbols(
            org,
            ns,
            list(ids),
            direction="callees",
            edge_kinds=["calls", "inherits"],
            with_revision=True,
            min_confidence=0.9,
            ordered=False,
            limit=remaining + 1,
        )
        remaining -= len(edges)
        if remaining < 0:
            return None
        for edge in edges:
            kind = edge["edge_kind"]
            if (
                edge["tier"] != "treesitter"
                or edge.get("resolved", True) is not True
                or kind not in ("calls", "inherits")
                # The store returns Float32 grades. A repo-wide bare name scores 0.6.
                or round(edge["confidence"], 6) not in (0.9, 1.0)
            ):
                continue
            source = nodes[edge["from_symbol_id"]]
            target = nodes.get(edge["to_symbol_id"])
            if not target or source.file == target.file:
                continue
            owner = source.row
            # Class initializers can contain real calls without a method as their owner.
            if kind == "calls" and owner["kind"] not in ("function", "method", "fixture"):
                continue
            if (
                edge["path"] != owner["path"]
                or (
                    kind == "inherits"
                    and (
                        owner["kind"] not in ("class", "struct", "interface")
                        or target.row["kind"] not in TYPE_KINDS
                    )
                )
                or edge["from_qualified_name"] != owner["qualified_name"]
                or edge["to_qualified_name"] != target.row["qualified_name"]
                or _indexed_commit(edge["indexed_commit"]) != owner["indexed_commit"]
            ):
                return None
            if not owner["start_line"] <= edge["line"] <= owner["end_line"]:
                # A decorator or second definition can share this ID. Trust neither direction.
                disputed.add(edge["from_symbol_id"])
            else:
                observations.add((edge["from_symbol_id"], edge["to_symbol_id"], kind))
    # A disputed pair can spend the last owner read on its other endpoint.
    endpoints = {
        sid
        for caller, callee, _ in observations
        if caller not in disputed and callee not in disputed
        for sid in (caller, callee)
    }
    edge_batches = ceil(len(nodes) / EDGE_READ_IDS_MAX)
    owner_batches = ceil(len(endpoints) / EDGE_READ_IDS_MAX)
    if edge_batches + owner_batches > _MAX_READS or owner_batches > budget.left:
        raise _ReadLimit
    budget.reserved = 0
    verified = await _verified_owners(repo, org, ns, nodes, endpoints) if endpoints else set()
    links: dict[int, set[Link]] = {}
    for caller, callee, kind in observations:
        if caller not in verified or callee not in verified:
            continue
        source, target = nodes[caller], nodes[callee]
        links.setdefault(source.file, set()).add(
            (source.declaration, target.file, target.declaration, kind)
        )
    if (disputed or observations) and not links:
        return None
    return links


def _project(files: list[Row], nodes: dict[str, _Node], links: dict[int, set[Link]]) -> list[Row]:
    """Use the actual parser declaration only at a verified link endpoint."""
    result = [
        {
            **file,
            "declarations": list(file["declarations"]),
            "links": [list(t) for t in sorted(links.get(i, ()))],
        }
        for i, file in enumerate(files)
    ]
    ends: set[tuple[int, int]] = set()
    for i, group in links.items():
        for a, j, b, _ in group:
            ends.update(((i, a), (j, b)))
    for i, j, row in nodes.values():
        if (i, j) in ends and files[i]["declarations"][j]["tier"] == "scip":
            result[i]["declarations"][j] = {k: row[k] for k in files[i]["declarations"][j]}
    return result


async def linked_files(
    repo: CodeRepo,
    org: str,
    ns: str,
    files: list[Row],
    rows: dict[str, list[Row]],
    *,
    started: float | None,
) -> list[Row] | None:
    if len(rows) < 2:
        return None

    with code_span("files.links") as span:
        try:
            budget = _read_budget(started)
            nodes = _nodes(files, rows)
            if len(nodes) > _MAX_SYMBOLS or len({n.file for n in nodes.values()}) < 2:
                return None
            with (
                degradations.scoped(),
                ch.stops_when_cut(),
                ch.sequential_reads(),
                ch.checked_read_attempts(budget.charge),
                ch.statement_timeout(budget.statement_s),
                ch.statement_ceilings(
                    max_rows_to_read=250_000,
                    max_bytes_to_read=32 << 20,
                    max_result_rows=_MAX_SITES + 1,
                    max_result_bytes=2 << 20,
                    max_memory_usage=64 << 20,
                ),
            ):
                async with asyncio.timeout(budget.deadline - time.monotonic()):
                    links = await _read(repo, org, ns, nodes, budget)
                if time.monotonic() >= budget.deadline:
                    raise TimeoutError
                if links is None or not degradations.keepable():
                    span_attrs(span, route="withheld")
                    return None
        except (PermissionError, HTTPException):
            raise
        except _ReadLimit:
            span_attrs(span, route="read_limit")
            return None
        except TimeoutError:
            span_attrs(span, route="timeout")
            return None
        except Exception as exc:  # noqa: BLE001 — a failed graph read leaves declarations intact
            span_attrs(span, route="timeout" if timed_out(exc) else "unavailable")
            return None
        span_attrs(span, results=sum(map(len, links.values())))
        return _project(files, nodes, links)

"""Cross-file calls and inheritance witnessed by the parser in one declaration listing.

Links are positive observations. An absent link cannot rule out a dependency.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from itertools import batched
from math import ceil
from typing import Any, NamedTuple

from starlette.exceptions import HTTPException

from server.code.app.common import optional_read_scale
from server.code.app.index.pr_overlay import TYPE_KINDS
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.resolve import _indexed_commit
from server.code.domain.extract.lang_python import module_scope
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
    parent: str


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


def _function_parents(file: Row, rows: list[Row]) -> dict[str, str]:
    """A nested Python def shares the enclosing function's chunk."""
    if file.get("lang") != "python" or not file["path"].endswith(".py"):
        return {}
    prefix = module_scope(file["path"]) + "::"
    counts = Counter(d["qualified_name"] for d in file["declarations"])
    functions = {
        r["qualified_name"]: r
        for r in rows
        if r["tier"] == "treesitter"
        and r["indexed_commit"] == file["indexed_commit"]
        and r["kind"] == "function"
        and counts[r["qualified_name"]] == 1
        and r["qualified_name"].startswith(prefix)
        and r["qualified_name"].rpartition("::")[2] == r["name"]
    }
    parents = {}
    for name, child in functions.items():
        parent = functions.get(name.rpartition("::")[0])
        if (
            parent
            and parent["start_line"] < child["start_line"]
            and child["end_line"] <= parent["end_line"]
        ):
            parents[child["symbol_id"]] = parent["symbol_id"]
    return parents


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
        group = rows.get(file["path"], [])
        parents = _function_parents(file, group) if not test else {}
        for row in group:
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
                dest[sid] = _Node(i, j, row, parents.get(sid, ""))
    # Optional ties must leave enough reads to verify every node.
    if len(nodes) + len(tied) <= min(_MAX_SYMBOLS, _MAX_READS // 2 * EDGE_READ_IDS_MAX):
        nodes.update(tied)
    return nodes


async def _verified_owners(
    repo: CodeRepo,
    org: str,
    ns: str,
    nodes: dict[str, _Node],
    endpoints: set[str],
    parents: set[str],
) -> tuple[set[str], set[str]]:
    # Look beyond the symbol table even for a full listing. Two platform
    # files can share a declaration ID, leaving only one row in that table.
    model = served_model_label(settings.embedding_model)
    verified: set[str] = set()
    whole: set[str] = set()
    for ids in batched(sorted(endpoints | parents), EDGE_READ_IDS_MAX):
        rows = await repo.chunk_tag_owners(
            org, ns, list(ids), model, with_function=not parents.isdisjoint(ids)
        )
        counts = Counter(r["symbol_id"] for r in rows)
        if not counts.keys() <= set(ids) or any(n > 2 for n in counts.values()):
            return set(), set()
        for row in rows:
            sid = row["symbol_id"]
            expected = nodes[sid].row
            if (
                counts[sid] != 1
                or row["path"] != expected["path"]
                or _indexed_commit(row["indexed_commit"]) != expected["indexed_commit"]
            ):
                if sid in endpoints:
                    return set(), set()
                continue
            if sid in endpoints:
                verified.add(sid)
            if sid in parents and tuple(row["function_chunk"]) == (
                expected["qualified_name"],
                expected["start_line"],
                expected["end_line"],
            ):
                whole.add(sid)
    return verified, whole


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
    # A disputed caller can share its enclosing chunk with another caller.
    observations = {
        (caller, callee, kind)
        for caller, callee, kind in observations
        if caller not in disputed and callee not in disputed
    }
    endpoints = {sid for caller, callee, _ in observations for sid in (caller, callee)}
    edge_batches = ceil(len(nodes) / EDGE_READ_IDS_MAX)
    owner_batches = ceil(len(endpoints) / EDGE_READ_IDS_MAX)
    if edge_batches + owner_batches > _MAX_READS or owner_batches > budget.left:
        raise _ReadLimit
    budget.reserved = 0
    # Parent tags can use spare slots, never an extra batch. Check the
    # child's own tag too, including on paths outside the listing.
    parents = {nodes[caller].parent for caller, _, kind in observations if kind == "calls"}
    parents.intersection_update(nodes)
    parents.difference_update(disputed)
    if len(endpoints | parents) > owner_batches * EDGE_READ_IDS_MAX:
        parents.intersection_update(endpoints)
    verified, whole = await _verified_owners(repo, org, ns, nodes, endpoints, parents)
    links: dict[int, set[Link]] = {}
    for caller, callee, kind in observations:
        # The site supplies the caller's path. The target needs its own tag.
        if callee not in verified or (caller not in verified and nodes[caller].parent not in whole):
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
    for i, j, row, _ in nodes.values():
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

"""The edge walks under callers, callees and impact: the edge kinds followed, the
one-hop walk, the multi-hop impact expansion, and the PR overlay rows merged into them.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from server.code.api.models_symbol import CodeCallersInput, CodeEdgeWire
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.call_sites import reconcile_callers
from server.code.app.symbol.resolve import _seed_ids_of
from server.code.store.index import CodeRepo
from server.code.store.index import prefer_scip_edges as _prefer_scip_edges
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.core.errors import ValidationError, WrongRepositoryError
from server.observability import degradations

if TYPE_CHECKING:
    from collections.abc import Collection

    from server.code.app.index.pr_overlay import Merged, PrOverlay
    from server.code.domain.index.overlay_merge import OverlayChange

logger = logging.getLogger(__name__)


# The edge kinds the callers / callees walks follow: calls and the class relations, plus a
# SQL statement's table reads and writes, so `code.callers` on a table answers "who reads /
# writes it".
_GRAPH_EDGE_KINDS = ["calls", "inherits", "overrides", "fixture_use", "reads", "writes"]


def _walk_kinds(input: CodeCallersInput) -> list[str]:
    """The edge kinds a callers / callees walk follows: every graph kind unless the
    request names a subset. A name outside the graph's kinds is a 400, not a silent empty
    answer."""
    wanted = list(input.edge_kinds or [])[:8]
    if not wanted:
        return _GRAPH_EDGE_KINDS
    kinds = [k for k in wanted if k in _GRAPH_EDGE_KINDS]
    if not kinds:
        raise ValidationError(
            f"edge_kinds must name one of {', '.join(_GRAPH_EDGE_KINDS)}; got {wanted!r}"
        )
    return kinds


async def _hop_rows(
    repo: CodeRepo,
    org: str,
    ns: str,
    frontier: list[str],
    direction: str,
    kinds: list[str],
    limit: int,
    min_confidence: float,
    mixed: bool,
) -> tuple[list[dict[str, Any]], bool]:
    sites = mixed and "calls" in kinds
    evidence: dict[str, Any] = {"with_revision": True, "with_sites": True} if sites else {}
    rows = await repo.edges_for_symbols(
        org,
        ns,
        frontier,
        direction=direction,
        edge_kinds=kinds,
        limit=limit,
        min_confidence=min_confidence,
        **evidence,
    )
    # Count the raw rows. Reconciling the tiers cannot undo an earlier cut.
    cut = len(rows) >= limit
    rows = _prefer_scip_edges(rows)
    if sites and direction == "callers":
        rows = await reconcile_callers(repo, org, ns, rows, frontier)
    return rows, cut


async def _walk_edges(
    repo: CodeRepo,
    org: str,
    ns: str,
    input: CodeCallersInput,
    *,
    direction: str,
    seed_ids: list[str],
    via_for: dict[str, str],
    overlay: PrOverlay | None,
    via_member: dict[str, str],  # member id -> owner qualified name
    mixed: bool = False,
) -> tuple[list[CodeEdgeWire], bool, int, dict[int, int], list[str], tuple[OverlayChange, ...]]:
    """The bounded hop walk of code.callers / code.callees: (edges, truncated, hops,
    distinct next-frontier size per hop, the symbols past the seeds whose edges it read,
    what `overlay` changed among the edges of the hops, each once).
    An edge whose near end is a dispatch seed carries that seed's qualified name as
    `via_override`; `max_nodes` bounds the union."""
    from server.code.domain.extract.registration import is_registration_caller

    edges_out: list[CodeEdgeWire] = []
    frontier = seed_ids
    seen_edges: set[tuple[str, str, str, str, int]] = set()
    seen_nodes: set[str] = set(seed_ids)
    truncated = False
    hops = 0
    by_hop_counts: dict[int, int] = {}
    expanded: list[str] = []
    changes: dict[OverlayChange, None] = {}
    kinds = _walk_kinds(input)
    read_limit = input.max_nodes * 2
    for _hop in range(max(1, min(input.depth, 3))):
        if not frontier:
            break
        if len(edges_out) >= input.max_nodes:
            truncated = True  # a frontier is left unwalked
            break
        hops += 1
        if _hop:
            expanded.extend(frontier)
        with code_span(f"{direction}.hop", depth=_hop + 1, seeds=len(frontier)) as sp:
            rows, cut = await _hop_rows(
                repo,
                org,
                ns,
                frontier,
                direction,
                kinds,
                read_limit,
                input.min_confidence,
                mixed and overlay is None,
            )
            truncated |= cut
            merged = _with_overlay_rows(
                rows,
                overlay,
                frontier,
                direction=direction,
                kinds=kinds,
                min_confidence=input.min_confidence,
            )
            rows = merged.rows
            changes.update(dict.fromkeys(merged.changes))
            span_attrs(sp, edges=len(rows))
        next_frontier: list[str] = []
        for r in rows:
            key = (
                str(r["edge_kind"]),
                str(r["from_symbol_id"]),
                str(r["to_symbol_id"]),
                str(r["path"]),
                int(r["line"]),
            )
            if key in seen_edges:
                continue
            seen_edges.add(key)
            if len(edges_out) >= input.max_nodes:
                truncated = True
                break
            near = str(r["to_symbol_id"]) if direction == "callers" else str(r["from_symbol_id"])
            owner = via_member.get(near, "")
            if owner and str(r["from_qualified_name"]).startswith(owner + "::"):
                continue  # a member calling a sibling is not a caller of the class
            edges_out.append(
                CodeEdgeWire(
                    edge_kind=str(r["edge_kind"]),
                    from_symbol=str(r["from_qualified_name"]),
                    to_symbol=str(r["to_qualified_name"]),
                    from_symbol_id=str(r["from_symbol_id"]),
                    to_symbol_id=str(r["to_symbol_id"]),
                    path=str(r["path"]),
                    line=int(r["line"]),
                    tier=str(r["tier"]),
                    confidence=float(r["confidence"]),
                    resolved=bool(r.get("resolved", True)),
                    via_override=via_for.get(near, ""),
                    # the caller is a registration function: the class is reached
                    # through a registry, not a call site
                    via="registration"
                    if is_registration_caller(str(r["from_qualified_name"]))
                    else ("member" if owner else ""),
                )
            )
            nxt = str(r["from_symbol_id"]) if direction == "callers" else str(r["to_symbol_id"])
            if nxt not in seen_nodes:
                seen_nodes.add(nxt)
                next_frontier.append(nxt)
        by_hop_counts[_hop + 1] = len(next_frontier)
        frontier = next_frontier
    return edges_out, truncated, hops, by_hop_counts, expanded, tuple(changes)


def _hop_counts(impacted: dict[str, dict[str, Any]]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for v in impacted.values():
        h = int(v.get("hop") or 0)
        counts[h] = counts.get(h, 0) + 1
    return dict(sorted(counts.items()))


_IMPACT_READ_LIMIT = 300


class CallerReads:
    """Share matching incoming reads across the two walks in a single impact request."""

    def __init__(self, repo: CodeRepo, org: str, ns: str) -> None:
        self._repo = repo
        self._org = org
        self._ns = ns
        self._reads: dict[
            tuple[tuple[str, ...], int], asyncio.Task[tuple[list[dict[str, Any]], bool]]
        ] = {}

    async def read(self, frontier: list[str], limit: int) -> tuple[list[dict[str, Any]], bool]:
        # Order matters when the store binds only the first IDs. The test walk
        # may still be resolving definitions when the radius finishes a hop.
        key = (tuple(frontier), limit)
        if key not in self._reads:
            self._reads[key] = asyncio.create_task(
                _caller_rows(self._repo, self._org, self._ns, list(frontier), read_limit=limit)
            )
        return await self._reads[key]


async def _expand_impact(
    callers: CallerReads,
    seed_ids: list[str],
    depth: int,
    *,
    read_limit: int,
    overlay: PrOverlay | None,
) -> tuple[dict[str, dict[str, Any]], bool, tuple[OverlayChange, ...]]:
    """Reverse edges (callers/inherits/overrides), depth <= 2, scip preferred.
    Returns (impacted, capped, changes): capped is True when a hop's edge read hit
    `read_limit`, so the per-hop counts are themselves floors. `overlay` is a PR's
    post-image: each hop's rows are as it leaves them (`apply_overlay`), and `changes` is
    what it changed among them, each once."""
    from server.code.domain.extract.registration import is_registration_caller

    impacted: dict[str, dict[str, Any]] = {}
    frontier = seed_ids
    capped = False
    changes: dict[OverlayChange, None] = {}
    for _hop in range(max(1, min(depth, 2))):
        if not frontier:
            break
        rows, hop_capped = await callers.read(frontier, read_limit)
        merged = _with_overlay_rows(rows, overlay, frontier, direction="callers")
        capped = capped or hop_capped
        changes.update(dict.fromkeys(merged.changes))
        frontier = []
        for r in merged.rows:
            sid = str(r["from_symbol_id"])
            if sid not in impacted and sid not in seed_ids:
                impacted[sid] = {
                    "qualified_name": str(r["from_qualified_name"]),
                    "path": str(r["path"]),
                    "hop": _hop + 1,
                    "tier": str(r["tier"]),
                }
                # A registration function reached the seed through a registry; the key
                # rides only when it applies.
                if is_registration_caller(str(r["from_qualified_name"])):
                    impacted[sid]["via"] = "registration"
                frontier.append(sid)
    return impacted, capped, tuple(changes)


async def _caller_rows(
    repo: CodeRepo,
    org: str,
    ns: str,
    frontier: list[str],
    *,
    read_limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Count rows against the read cap before reconciling compiler and parser edges."""
    rows = await repo.edges_for_symbols(
        org,
        ns,
        frontier,
        direction="callers",
        edge_kinds=_GRAPH_EDGE_KINDS,
        limit=read_limit,
    )
    capped = len(rows) >= read_limit
    return _prefer_scip_edges(rows), capped


async def callers_depth1(
    repo: CodeRepo, org: str, ns: str, seed_ids: list[str], *, read_limit: int = 200
) -> tuple[list[dict[str, Any]], bool]:
    """The edges into `seed_ids` from their direct callers, one row an edge with the
    caller (`from_qualified_name`, `path`) and the seed it reaches (`to_symbol_id`,
    `to_qualified_name`), and whether the read was cut: it hit `read_limit`, or it bound
    only the first `EDGE_READ_IDS_MAX` seeds. A caller that is itself a seed is left
    out."""
    if not seed_ids:
        return [], False
    rows, capped = await _caller_rows(repo, org, ns, seed_ids, read_limit=read_limit)
    seeds = set(seed_ids)
    kept = [r for r in rows if str(r["from_symbol_id"]) not in seeds]
    return kept, capped or len(seed_ids) > EDGE_READ_IDS_MAX


def _with_overlay_rows(
    rows: list[dict[str, Any]],
    overlay: PrOverlay | None,
    frontier: list[str],
    *,
    direction: str,
    kinds: Collection[str] = (),
    min_confidence: float = 0.0,
) -> Merged:
    from server.code.app.index.pr_overlay import apply_overlay

    return apply_overlay(
        rows, overlay, frontier, direction=direction, kinds=kinds, min_confidence=min_confidence
    )


def _overlay_added_rows(overlay: PrOverlay | None) -> list[dict[str, Any]]:
    """The functions a PR adds, as touched rows (`via: "added"`, tier `overlay`): the
    seeds the index cannot supply."""
    if overlay is None or not overlay.ok:
        return []
    return [{**s.row(), "via": "added"} for s in overlay.added]


def _with_overlay_seeds(
    seeds: list[dict[str, Any]], overlay: PrOverlay | None, name: str, symbol_id: str
) -> list[dict[str, Any]]:
    """`seeds`, the index's definitions of `name`, with the PR's own of that name when the
    index has none or the PR takes one away: a definition that moves to another module, file
    or class has a new id there, and the calls that follow it have edges to that id alone. An
    old qualified name names none of them. A `symbol_id` the index does not have is one of
    the PR's own."""
    if overlay is None or not overlay.ok:
        return seeds
    if symbol_id:
        own = (s for s in (*overlay.symbols, *overlay.types) if s.symbol_id == symbol_id)
        return seeds or [s.row() for s in own]
    ids = set(_seed_ids_of(seeds))
    # a file that is no longer there counts too: `gone` does not hold every id of one
    left = overlay.replaced.difference(overlay.parsed)
    if seeds and ids.isdisjoint(overlay.gone) and left.isdisjoint(str(r["path"]) for r in seeds):
        return seeds
    return [*seeds, *(s.row() for s in overlay.symbols_named(name) if s.symbol_id not in ids)]


async def _pr_overlay(repo: CodeRepo, org: str, ns: str, pr_number: int) -> Any:
    """The overlay of the request's working tree or of the PR, or one whose `reason` says
    why it is off; a failed load is `overlay_note: error` and the read continues on the
    index alone. A working tree of another repository is refused."""

    from server.code.app.index import pr_overlay as po

    try:
        return await po.overlay_for_namespace(repo, org, ns, pr_number)
    except WrongRepositoryError:
        raise
    except Exception as e:  # noqa: BLE001 — the overlay is additive; the index answers
        degradations.partial("code_index", "pr_overlay_unread", e)
        logger.warning("code overlay for PR %s failed: %s", pr_number, e)
        return po.PrOverlay(pr_number=int(pr_number), reason=po.LOAD_FAILED)

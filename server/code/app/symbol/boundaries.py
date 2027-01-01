"""Read dynamic dispatch sites from a bounded set of live function bodies."""

from __future__ import annotations

import asyncio
from itertools import islice

from server.code.app.spans import code_span
from server.code.app.symbol.dispatch_target import locate
from server.code.app.symbol.edit_reads import _revision
from server.code.app.symbol.flow import _Read, _snapshot
from server.code.app.symbol.resolve import _extent
from server.code.domain.extract import bounded_parse
from server.code.domain.flow import MAX_SITES, Row
from server.code.store.index import CodeRepo
from server.core import request_work
from server.core.ch import pool_has_room, stops_when_cut
from server.observability import degradations
from server.observability.budgets import effective_budget_ms
from server.settings.catalog import OP_BUDGETS_P99_MS

_BOUND_S = 0.25  # not a setting: optional diagnostics share the request deadline
MAX_OWNERS = 4  # not a setting: body reads shared by seeds and the end of a failed walk


async def _sites(
    read: _Read, seeds: list[Row], frontier: dict[str, str], deadline: float
) -> Row | None:
    # The parser span can have a different ID. Only use IDs of this definition,
    # never compiler IDs borrowed from another overload.
    groups = [
        [str(sid) for sid in (row.get("tier_ids") or [row["symbol_id"]])[:2]] for row in seeds
    ]
    await read.load(
        [sid for group in groups for sid in group] + list(frontier), intermediate=bool(frontier)
    )
    # The selection predates this snapshot. An ID can survive a move, and a
    # joined compiler row carries the extent of the parser definition.
    owners = []
    for seed, group in zip(seeds, groups, strict=True):
        revision = _revision(seed)
        tier = "treesitter" if seed.get("tier_ids") else seed["tier"]
        for sid in read.endpoint_ids(group, seed):
            current = read.nodes[sid]
            if (
                current["tier"] != tier
                or _extent(current) != _extent(seed)
                or (revision and _revision(current) != revision)
            ):
                return None
            owners.append(sid)
    if not owners:
        return None
    for sid, name in frontier.items():
        row = read.nodes.get(sid)
        if row and row["qualified_name"] == name:
            owners.append(read.aliases.get(sid, sid))
    ids = list(dict.fromkeys(owners))[:MAX_OWNERS]
    await read.sources(ids)
    sites = [dict(b, owner=sid) for sid in ids for b in read.facts[sid].boundaries]
    if sites and (
        await read.evidence.definition_stop(ids)
        or await read.evidence.freshness_stop(read.checked, read.stale)
    ):
        return None
    if deadline:
        await locate(read, sites, deadline)
    return (
        dict(boundaries=sites[:MAX_SITES], boundaries_more=len(sites[MAX_SITES:]))
        if sites
        else None
    )


async def dispatch_boundaries(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: list[Row],
    *,
    op: str,
    frontier: dict[str, str] | None = None,
) -> Row:
    """Optional source hints. A busy pool, drift or a missed deadline drops the hints."""
    if not seeds or not pool_has_room(1):
        return {}
    seeds = seeds[:MAX_OWNERS]
    leaves = dict(islice((frontier or {}).items(), MAX_OWNERS - len(seeds)))
    wall = effective_budget_ms(op, OP_BUDGETS_P99_MS[op]) / 1000
    remaining = min(_BOUND_S, (wall - request_work.age_s()) / 2)
    if remaining <= 0:
        return {}
    wait = bounded_parse.LOCK_WAIT.set(bounded_parse.LockWait(remaining))
    try:
        with code_span("graph.boundaries"), stops_when_cut():
            async with asyncio.timeout(remaining):
                read = _Read(repo, org, ns)
                deadline = (
                    asyncio.get_running_loop().time() + remaining
                    if op in ("code.callers", "code.callees")
                    else 0.0
                )
                result = await _snapshot(read, lambda: _sites(read, seeds, leaves, deadline))
                for site in result.get("boundaries", []):
                    if candidate := site.get("selection", {}).get("candidate"):
                        candidate["head"] = result["head"]
                return {k: result[k] for k in ("boundaries", "boundaries_more") if k in result}
    except Exception as err:  # noqa: BLE001 — source hints must never fail a graph answer
        degradations.partial("code_index", "boundaries_unread", err)
        return {}
    finally:
        bounded_parse.LOCK_WAIT.reset(wait)

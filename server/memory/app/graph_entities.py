"""The entities a namespace summary and an outline list from a ranking of the graph.

The ranking (`store.graph_reads.TOP_ENTITIES_SQL`, `HUBS_SQL`) counts every pair that
was not retired, so it can rank an entity that only deleted memories named. Once the
relink pass has gone past the namespace an entity is listed only while a pair a live
row names holds it: the read ranks, tests the candidates and, when too few pass, ranks
further down once.

A cluster of names the namespace's identity reads as one entity is listed once, under
its display name with its names' degrees summed, and a hidden name not at all: the read
lists three times the entities asked for, resolves them (`identity.resolve_stored`) and
keeps the strongest clusters (`identity.per_cluster`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from server.memory.app import graph_support, identity
from server.memory.store import graph_reads
from server.memory.store.fact_relations import SCAN
from server.memory.store.graph_support import WINDOW
from server.observability import metrics


async def _named(ch: Any, op: str, org: str, namespace: str, entities: list[str]) -> set[str]:
    """The entities of `entities` that a pair a live row names holds. Each entity's
    strongest pairs are tested first. Every pair is then tested of the entities that
    read could not decide, and of no other: a row of the first read is the answer for
    its entity unless it is `short`. That second read is counted
    (`loom.memory.graph.support_rereads`)."""
    if not entities:
        return set()
    windowed, whole = graph_reads.named_statements()
    params = {
        "org": org,
        "ns": namespace,
        "frontier": entities,
        "visited": [],
        "top_k_per_hop": 1,
        "min_co": 1,
    }
    rows = await ch.query_all(windowed, params=params)
    short = sorted({str(r["src"]) for r in rows if r.get("short")})
    named = {str(r["src"]) for r in rows if not r.get("short")}
    if short:
        metrics.record_graph_support_reread(op=op)
        again = await ch.query_all(whole, params={**params, "frontier": short})
        named |= {str(r["src"]) for r in again}
    return named


async def _listed(
    ch: Any,
    sql: str,
    *,
    op: str,
    org: str,
    namespace: str,
    limit: int,
    spare: int = 1,
    keep: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """The first `limit` rows of `sql` (a ranking of entities, at most `{lim}` of them)
    whose entity `keep` takes and, under the support test, a pair a live row names
    holds.

    Before the relink pass has gone past the namespace the ranking's first
    `limit * spare` rows are read, as they were. After it the first `limit * WINDOW`
    are tested; when fewer than `limit` pass and the ranking holds more, it is read
    again to `limit * SCAN`, the rest are tested, and the answer is what was found."""
    params = {"org": org, "ns": namespace}
    kept = keep or (lambda entity: True)
    if not await graph_support.applies(org, namespace):
        rows = await ch.query_all(sql, params={**params, "lim": limit * spare})
        return [r for r in rows if kept(str(r["entity"]))][:limit]
    listed: list[dict[str, Any]] = []
    tested: set[str] = set()
    for scan in (WINDOW, SCAN):
        rows = await ch.query_all(sql, params={**params, "lim": limit * scan})
        fresh = [r for r in rows if str(r["entity"]) not in tested and kept(str(r["entity"]))]
        named = await _named(ch, op, org, namespace, [str(r["entity"]) for r in fresh])
        tested.update(str(r["entity"]) for r in rows)
        listed += [r for r in fresh if str(r["entity"]) in named]
        if len(listed) >= limit or len(rows) < limit * scan:
            break
    return listed[:limit]


async def _clustered(
    ch: Any, rows: list[dict[str, Any]], *, op: str, org: str, namespace: str, limit: int
) -> list[dict[str, Any]]:
    """The `entity` and `degree` of the `limit` strongest clusters of the listed `rows`."""
    found = await identity.resolve_stored(
        org, namespace, [str(r["entity"]) for r in rows], op=op, ch=ch
    )
    counted = ((str(r["entity"]), int(r.get("degree") or 0)) for r in rows)
    return [
        {"entity": entity, "degree": degree}
        for entity, degree in identity.per_cluster(found, counted, limit)
    ]


async def top_entities(
    ch: Any, *, org: str, namespace: str, limit: int, keep: Callable[[str], bool]
) -> list[dict[str, Any]]:
    """The `entity` and `degree` of the namespace's `limit` strongest clusters of the
    entities `keep` takes, for `namespace.summary`. The ranking is read twice over what
    is listed, so `keep` still fills it."""
    op = "namespace.summary"
    rows = await _listed(
        ch,
        graph_reads.TOP_ENTITIES_SQL,
        op=op,
        org=org,
        namespace=namespace,
        limit=limit * 3,
        spare=2,
        keep=keep,
    )
    return await _clustered(ch, rows, op=op, org=org, namespace=namespace, limit=limit)


async def hubs(ch: Any, *, org: str, namespace: str, limit: int) -> list[dict[str, Any]]:
    """The `entity` and `degree` of the namespace's `limit` highest-degree clusters, for
    `memory.outline`."""
    op = "memory.outline"
    rows = await _listed(
        ch, graph_reads.HUBS_SQL, op=op, org=org, namespace=namespace, limit=limit * 3
    )
    return await _clustered(ch, rows, op=op, org=org, namespace=namespace, limit=limit)

"""The clusters a search routes a derived shadow's label sets by, of documents and of
memories: the generation its target's `generation` row names, with the runs, probes and
codes multiplier the row records and each set's fresh tier (`domain.fresh_rows`),
loaded once per (class, org, target, model, row value) into one cache for the process,
whose bytes bound the clusters of both classes.

A shadow's rows move only while its `generation` row names none, so the clusters a
value names are where the rows are as long as the row holds it. The documents build
(`server/knowledge/app/shadow_clusters.py`) and the memory build
(`server/memory/app/shadow_clusters.py`) each name their rows (`ShadowRows`).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Final

from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import methods, vector_centroids
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.core.vectors.index.domain import IndexSpec
from server.core.vectors.index.router_cache import (
    ROUTER_CACHE_SECONDS,
    RouterCache,
    loaded_weight,
)
from server.knowledge.domain import shadow_clusters as domain

# The shadows' clusters this process keeps, of every class, in bytes.
# not a setting: a process memory bound, as `copy_routers.ROUTER_CACHE_BYTES`
ROUTER_CACHE_BYTES: Final = 1 << 28


@dataclass(frozen=True)
class ShadowRows:
    """Where a class keeps what a read of its shadows routes by: the index whose state
    table holds the target's rows, the class of its centroids, and the target's
    `generation` and `build` slots."""

    spec: IndexSpec
    cls: str
    generation_slot: str
    build_slot: str


# (class, org, target, model, the `generation` row's value)
Key = tuple[str, str, str, str, str]

_routers: RouterCache[Key, domain.ShadowClusters] = RouterCache(
    TtlCache(
        ROUTER_CACHE_SECONDS,
        name="knowledge.shadow_clusters",
        maxsize=1024,
        weigh=loaded_weight(lambda c: sum(int(x.matrix.nbytes) for x in c.by_set.values())),
        maxweight=ROUTER_CACHE_BYTES,
    ),
    unread=lambda key: f"shadow clusters of {log_value(key[2])} unread; its sets are read whole",
)


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def clusters_of(
    of: ShadowRows, org: str, target: str, *, model: str, value: str
) -> domain.ShadowClusters | None:
    """The clusters of `model` that the target's `generation` row names while it holds
    `value`, from the process's cache (`router_cache`); None for '' or a generation that
    cannot be read, whose sets a read takes whole."""
    if not value:
        return None
    return await _routers.get(
        (of.cls, org, target, model, value),
        functools.partial(load_generation, of, org, target, model, value),
    )


async def load_generation(
    of: ShadowRows, org: str, target: str, model: str, value: str
) -> domain.ShadowClusters | None:
    """The clusters of the generation the target's `generation` row names while it holds
    `value` (module docstring); None once the row holds another value, or when the store
    holds none of `model`."""
    generation = methods.generation_of(value)
    if not generation:
        return None
    held_rows = await index_state.read_slots(
        of.spec, [of.generation_slot, of.build_slot], org=org, namespace=target
    )
    rows = {str(r["slot"]): r for r in held_rows}
    row = rows.get(of.generation_slot) or {}
    if row.get("value") != value:
        return None
    held = await vector_centroids.read_generation(
        org, target, of.cls, DERIVED_SCOPE, model=model, generation=generation
    )
    if held is None:
        return None
    record = dict(row.get("detail") or {})
    built = dict((rows.get(of.build_slot) or {}).get("detail") or {})
    by_set = domain.by_set(
        generation,
        held.ids,
        held.matrix,
        held.rows,
        domain.runs_of(record.get(domain.SETS)),
        fresh=domain.fresh_rows(record, built, generation),
        codes_multiplier=int(record.get("codes_multiplier") or 0),
    )
    return domain.ShadowClusters(generation, by_set, probes=int(record.get("probes") or 0))

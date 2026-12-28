"""The centroids an `ivf` read of a coded copy routes by: the generation a scope's
`generation` row names while `ivf` serves it, loaded once per (class, org, namespace,
scope, model, row value) and kept in this process, in one cache every class shares, so a
replica's centroid memory has one bound. The documents' serving rule and load are
`server/knowledge/app/ivf_routers.py`'s; those of a class whose copy holds the rows of
the namespaces with an `ivf` scope alone (memory's `loom.memory_ivf` and
`loom.memory_chunk_ivf`) are here.

A generation is written whole and never changed, so a loaded one stays right for as long
as the row names it; the row is read from the org's cached state. Its value carries a
token of the serve that wrote it (`methods.generation_value`), so a generation numbered
again after an erasure is another key. A loaded one is kept
`router_cache.ROUTER_CACHE_SECONDS`, so a generation no read routes by any more leaves
the process. The concurrent reads of a scope that miss share one load. With no serving
generation, with every index turned off for the deployment, or when the row or the
centroids cannot be read, there are none: a read scans the scope's copy rows as one
cluster. Nothing here fails a read. A derived shadow's clusters, kept by label set, have
a cache of their own (`server/knowledge/app/shadow_clusters.py`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, ivf, methods, vector_centroids
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VectorClass
from server.core.vectors.index.domain import IVF, IndexSpec
from server.core.vectors.index.router_cache import (
    ROUTER_CACHE_SECONDS,
    RouterCache,
    loaded_weight,
)

# The centroids this process keeps, in bytes, of every class. A generation holds at most
# TRAIN_SAMPLE_BYTES / 2 / SAMPLE_PER_CLUSTER float32 values (`ivf.clusters_for` caps
# its clusters times their dimensions there), about 27 MiB, so this holds 38 of the
# largest. not a setting: a process memory bound
ROUTER_CACHE_BYTES: Final = 1 << 30

# (class, org, namespace, scope of the generation row, model, the row's value)
Key = tuple[str, str, str, str, str, str]

_routers: RouterCache[Key, ivf.Centroids] = RouterCache(
    TtlCache(
        ROUTER_CACHE_SECONDS,
        name="vector.ivf_routers",
        maxsize=4096,
        weigh=loaded_weight(lambda c: int(c.matrix.nbytes)),
        maxweight=ROUTER_CACHE_BYTES,
    ),
    unread=lambda key: f"ivf centroids of {log_value(key[2])} unread; read as one cluster",
)


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def routed(
    key: Key, load: Callable[[], Awaitable[ivf.Centroids | None]]
) -> ivf.Centroids | None:
    """The centroids `key` names: kept in the process's cache, else loaded by `load`
    once for every caller that misses together, and kept; a load that fails is
    remembered as none for a few seconds."""
    return await _routers.get(key, load)


async def serving_value(
    spec: IndexSpec, org: str, namespace: str, cls: VectorClass, scope: str
) -> str:
    """The value of the scope's `generation` row while `ivf` serves it; '' with none,
    for another method, or when the state cannot be read."""
    values = await index_state.slot_values(spec, org)
    if values is None:
        return ""
    held = methods.method_from(values, namespace, cls, scope)
    if held.serving != "ivf":
        return ""
    slot = methods.slot("generation", cls, methods.build_scope(cls, scope, IVF))
    return values.get((namespace, slot), "")


async def centroids(
    spec: IndexSpec, org: str, namespace: str, cls: VectorClass, scope: str, model: str
) -> ivf.Centroids | None:
    """The scope's serving centroids of `model`, loaded through the default client into
    the process's cache; None with none to route by."""
    if budget.switched_off():
        return None
    value = await serving_value(spec, org, namespace, cls, scope)
    if not methods.generation_of(value):
        return None
    of = methods.build_scope(cls, scope, IVF)
    return await routed(
        (cls, org, namespace, of, model, value),
        lambda: load_generation(spec, org, namespace, cls, of, model=model, value=value),
    )


async def load_generation(
    spec: IndexSpec,
    org: str,
    namespace: str,
    cls: VectorClass,
    scope: str,
    *,
    model: str,
    value: str,
) -> ivf.Centroids | None:
    """The centroids of the generation the `generation` row's `value` names, read now,
    with the fresh tier, probes and multiplier the row records while it holds that
    value, and the settings' once it holds another; None when the table holds none of
    `model`."""
    generation = methods.generation_of(value)
    slot = methods.slot("generation", cls, scope)
    rows = await index_state.read_slots(spec, [slot], org=org, namespace=namespace)
    row = rows[0] if rows else {}
    held = await vector_centroids.read_generation(
        org, namespace, cls, scope, model=model, generation=generation
    )
    if held is None:
        return None
    detail = dict(row.get("detail") or {}) if str(row.get("value") or "") == value else {}
    return vector_centroids.centroids_of(held, generation, detail)

"""The centroids a document namespace's `ivf` reads route by and its writers assign by:
the serving generation its `generation` state row names, loaded once per (namespace,
model, generation) and kept in this process.

A generation is written whole and never changed, so a loaded one stays right for as
long as the row names it; the row is read from the org's cached state
(`STATE_CACHE_SECONDS`). A loaded one is still kept only ROUTER_CACHE_SECONDS: an
erasure of a namespace deletes its state rows with its generations, and its next build
numbers from 1 again. The concurrent reads and writes of a namespace that miss share
one load, which reads the centroids off the response straight into a matrix.

With no serving generation, with every index turned off for the deployment (the memory
budget at 0) or when the row or the centroids cannot be read, there are no centroids: a
read scans the whole coded copy as one cluster and a writer stores its rows in the fresh
tier (`cid` 0), which every read probes. Nothing here fails a read or a write.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache
from server.core.vectors.index import budget, ivf, methods
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids

log = logging.getLogger(__name__)

GENERATION_SLOT: Final = methods.slot("generation", "documents")
# How long a loaded generation is kept since its load.
# not a setting: a load reads one generation's rows, and the state row says which one
# serves.
ROUTER_CACHE_SECONDS: Final = 600.0
# How long a failed load is remembered.
# not a setting: it bounds how often a failing store is read again.
_UNREAD_SECONDS: Final = 5.0
# The centroids this process keeps, in bytes: 32,768 centroids of 3,072 dimensions take
# 400 MiB. not a setting: a process memory bound
ROUTER_CACHE_BYTES: Final = 1 << 30

Key = tuple[str, str, str, int]

_routers: TtlCache[Key, ivf.Centroids | None] = TtlCache(
    ROUTER_CACHE_SECONDS,
    name="knowledge.ivf_routers",
    maxsize=4096,
    weigh=lambda c: 0 if c is None else int(c.matrix.nbytes),
    maxweight=ROUTER_CACHE_BYTES,
)
_loads: SingleFlight[Key, ivf.Centroids | None] = SingleFlight()


def reset_cache() -> None:
    """Tests only."""
    _routers.clear()


async def serving_generation(org: str, namespace: str) -> int:
    """The generation the namespace's `generation` row names, from the org's cached
    state; 0 with none, or when the state cannot be read."""
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    return (
        0 if values is None else methods.generation_of(values.get((namespace, GENERATION_SLOT), ""))
    )


async def centroids(org: str, namespace: str, model: str) -> ivf.Centroids | None:
    """The namespace's serving centroids of `model`, loaded through the default client
    into the process's cache; None with none to route by."""
    if budget.switched_off():
        return None
    generation = await serving_generation(org, namespace)
    if not generation:
        return None
    key = (org, namespace, model, generation)
    held = _routers.get(key, MISS)
    if held is not MISS:
        return held
    return await _loads.run(key, lambda: _cached_load(key))


async def _cached_load(key: Key) -> ivf.Centroids | None:
    """`_load` of the key, kept in the cache; a load that fails is remembered as none
    for a few seconds."""
    org, namespace, model, generation = key
    started_at = _routers.generation
    try:
        found = await _load(org, namespace, model, generation)
    except Exception as e:  # noqa: BLE001 — unread centroids read the copy as one cluster
        log.warning(
            "ivf centroids of %s unread; read as one cluster: %s",
            log_value(namespace),
            error_summary(e),
        )
        _routers.put(key, None, ttl_s=_UNREAD_SECONDS, generation=started_at)
        return None
    _routers.put(key, found, generation=started_at)
    return found


async def _load(org: str, namespace: str, model: str, generation: int) -> ivf.Centroids | None:
    """The generation's centroids, with the band, fresh tier, probes and multiplier its
    `generation` row recorded while the row names it; with the settings' once the row
    names another (`centroids_of` of no detail). None when the table holds none of
    `model`."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [GENERATION_SLOT], org=org, namespace=namespace
    )
    names = bool(rows) and methods.generation_of(str(rows[0]["value"])) == generation
    detail = rows[0]["detail"] if names else {}
    held = await vector_centroids.read_generation(
        org, namespace, "documents", "", model=model, generation=generation
    )
    if held is None:
        return None
    return centroids_of(held, generation, detail)


def centroids_of(
    held: vector_centroids.Generation, generation: int, detail: Mapping[str, Any]
) -> ivf.Centroids:
    """A generation as a read routes by it, with what its `generation` row's detail
    records: the band, the fresh tier's rows, the probes and the codes multiplier."""
    return ivf.Centroids(
        generation=generation,
        matrix=held.matrix,
        ids=held.ids,
        sizes={**held.rows, 0: int(detail.get("fresh_rows") or 0)},
        band=int(detail.get("band") or 0),
        empty=ivf.empty_ids(held.ids, held.matrix),
        probes=int(detail.get("probes") or 0),
        codes_multiplier=int(detail.get("codes_multiplier") or 0),
    )

"""The centroids a document namespace's `ivf` reads route by and its writers assign by:
the serving generation its `generation` state row names, loaded once per (namespace,
model, row value) and kept in the process's centroid cache, which every class shares
(`copy_routers.routed`).

A generation is written whole and never changed, so a loaded one stays right for as
long as the row names it; the row is read from the org's cached state
(`STATE_CACHE_SECONDS`). The row's value carries a token of the serve that wrote it
(`methods.generation_value`), so the generation 1 of a namespace erased and clustered
again is another key than the one loaded before the erasure. The concurrent reads and
writes of a namespace that miss share one load, which reads the generation in one
response under a pool slot, never behind the stream slots that downloads hold
(`vector_centroids.read_generation`).

A namespace whose graph is asked for (`MethodState.asks_graph`: its `method` row says
`hnsw`, or it follows the class default and its graph's build was asked for) routes by
its generation too, once its clusters build named one (`vector_ivf_build`): its writers
file their rows into its clusters, and a search its graph cannot serve reads them.

With no serving generation, while `ivf` does not serve (`methods.method_from`: the class
default, a `method` row of another method, unless a move from `ivf` to it is still
checked, or a move to `ivf` whose check has not passed) and the graph is not asked for,
or when the row or the centroids cannot be read, there are no centroids: a read scans
the whole coded copy as one cluster and a writer stores its rows in the fresh tier
(`cid` 0), which every read probes. With every index turned off for the deployment (the
memory budget at 0) there are none either: a writer stores its rows in the fresh tier,
and no search reads the clusters (`vector_index_read.plan`). Nothing here fails a read
or a write.
"""

from __future__ import annotations

from server.core.vectors.index import budget, copy_routers, ivf, methods, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX


async def serving_value(org: str, namespace: str) -> str:
    """The value of the namespace's `generation` row while `ivf` serves it
    (`methods.method_from`): set by its `method` row, or moved from until the move's
    check passes; or while the namespace's graph is asked for (`MethodState.asks_graph`),
    whose clusters a search its graph cannot serve reads (`MethodState.generation`); from
    the org's cached state. '' with none, for another method or a class default no build
    reads, whose reads route by no cluster, or when the state cannot be read."""
    values = await index_state.slot_values(DOCUMENT_INDEX, org)
    if values is None:
        return ""
    held = methods.method_from(values, namespace, "documents")
    if not (held.asks_graph() or held.serving == vi.IVF):
        return ""
    return values.get((namespace, methods.GENERATION_SLOT), "")


async def centroids(org: str, namespace: str, model: str) -> ivf.Centroids | None:
    """The namespace's serving centroids of `model`, loaded through the default client
    into the process's cache; None with none to route by."""
    if budget.switched_off():
        return None
    value = await serving_value(org, namespace)
    if not methods.generation_of(value):
        return None
    return await copy_routers.routed(
        ("documents", org, namespace, "", model, value),
        lambda: load_generation(org, namespace, model, value),
    )


async def load_generation(org: str, namespace: str, model: str, value: str) -> ivf.Centroids | None:
    """The centroids of the generation the `generation` row's `value` names, read now,
    with the fresh tier, probes and multiplier the row recorded while it holds that
    value; with the settings' once it holds another (`centroids_of` of no detail). The
    band is the namespace's whichever generation is loaded, from its `table/documents`
    row, so a writer files its rows in the band's partitions. None when the table holds
    none of `model`. A generation that is gone was replaced, by an erasure's re-centre
    or a split, after the org's cached state was read: the generation the row names now
    is loaded in its place, with the row's detail."""
    generation = methods.generation_of(value)
    rows = {
        str(r["slot"]): r
        for r in await index_state.read_slots(
            DOCUMENT_INDEX,
            [methods.GENERATION_SLOT, methods.TABLE_SLOT],
            org=org,
            namespace=namespace,
        )
    }
    row = rows.get(methods.GENERATION_SLOT) or {}
    now = str(row.get("value") or "")
    named = dict(row.get("detail") or {})
    table = rows.get(methods.TABLE_SLOT)
    held = await vector_centroids.read_generation(
        org, namespace, "documents", "", model=model, generation=generation
    )
    if held is None:
        replaced = methods.generation_of(now)
        if not replaced or replaced == generation:
            return None
        generation, value = replaced, now
        held = await vector_centroids.read_generation(
            org, namespace, "documents", "", model=model, generation=generation
        )
        if held is None:
            return None
    detail = named if now == value else {}
    if table is not None:
        detail = {**detail, "band": table["detail"].get("band") or 0}
    return vector_centroids.centroids_of(held, generation, detail)

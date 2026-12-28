"""The statements on `loom.vector_centroids`, the centroids an `ivf` read routes a query
by, for every class that clusters a coded copy (the documents' and memory's builds): one
generation of a scope written whole, read back whole and looked for, and whole
generations deleted; and a generation as a read routes by it (`centroids_of`). The
namespace erasure's delete is the erasure's own (`server/erasure/store/steps_memory.py`).

A generation is never changed once written: reads move to it through the scope's
`generation` state row. The build and a split delete the generations below the one they
serve, never the serving one, only once no read can still route by them
(`build.unread_after_ms`); a re-centre deletes every other generation, or the one it
replaced, at once, and a read that routes by a generation gone loads the one the row
names now (`ivf_routers.load_generation`). Each delete is the writer's own request: a
lightweight `DELETE` of whole generations. Every read here is sequentially consistent,
as a writer under the clusters lease decides by it: a generation written on another
replica just before is seen.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from server.core import ch_stream
from server.core.ch import CHClient, get_client, own_write_reads
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import ivf

TABLE: Final = "loom.vector_centroids"

_SCOPE = (
    "org = {org:String} AND namespace = {ns:String} AND vector_class = {cls:String} "
    "AND scope = {scope:String}"
)
_GENERATION = f"{_SCOPE} AND embedding_model = {{model:String}} AND generation = {{g:UInt32}}"
# A generation's width (0 for none), then its rows as RowBinary (`_ROW`) in id order.
GENERATION_WIDTH: Final = f"SELECT any(length(centroid)) AS dim FROM {TABLE} WHERE {_GENERATION}"
READ_GENERATION: Final = (
    f"SELECT cid, rows, centroid FROM {TABLE} WHERE {_GENERATION} "
    "AND length(centroid) = {dim:UInt32} ORDER BY cid FORMAT RowBinary"
)
_ROW: Final = (("cid", "<u4"), ("rows", "<u8"), ("centroid", ch_stream.VECTOR))
# The newest generation the scope holds, of any model: a build numbers its own above it,
# so a generation written by a build that failed is never written over.
LATEST_GENERATION: Final = f"SELECT max(generation) AS g FROM {TABLE} WHERE {_SCOPE}"
# The generations below `g` but `keep`, the serving one (0, which no generation is, for
# none).
DELETE_GENERATIONS_BELOW: Final = (
    f"DELETE FROM {TABLE} WHERE {_SCOPE} AND generation < {{g:UInt32}} "
    "AND generation != {keep:UInt32} SETTINGS lightweight_deletes_sync = 0"
)
# Every generation but the serving one, applied on every replica before it returns: an
# erasure's re-centre leaves no centroid a training took from the vectors it erases.
DELETE_OTHER_GENERATIONS: Final = (
    f"DELETE FROM {TABLE} WHERE {_SCOPE} AND generation != {{g:UInt32}} "
    "SETTINGS lightweight_deletes_sync = 2"
)
# One generation, applied on every replica before it returns: the one a re-centre of
# recorded clusters replaced, beside a build's generation it keeps.
DELETE_GENERATION: Final = (
    f"DELETE FROM {TABLE} WHERE {_SCOPE} AND generation = {{g:UInt32}} "
    "SETTINGS lightweight_deletes_sync = 2"
)
# Whether the scope holds a generation, of any model.
HAS_GENERATION: Final = (
    f"SELECT 1 AS held FROM {TABLE} WHERE {_SCOPE} AND generation = {{g:UInt32}} LIMIT 1"
)
# The oldest and newest generations the scope holds, of any model; 0 and 0 with none.
GENERATION_SPAN: Final = (
    f"SELECT min(generation) AS lo, max(generation) AS hi FROM {TABLE} WHERE {_SCOPE}"
)


@dataclass(frozen=True)
class Generation:
    """One generation as the table holds it, in cluster id order."""

    ids: np.ndarray  # uint32
    matrix: np.ndarray  # float32, one row per id
    rows: dict[int, int]


def centroids_of(held: Generation, generation: int, detail: Mapping[str, Any]) -> ivf.Centroids:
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


def _scope(org: str, namespace: str, cls: str, scope: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "cls": cls, "scope": scope}


async def write_generation(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    model: str,
    generation: int,
    ids: Sequence[int] | np.ndarray,
    matrix: np.ndarray,
    rows: Sequence[int],
    seed: int,
    ch: _CHClient | None = None,
) -> None:
    """The whole generation in one insert, committed before it returns: one row per
    cluster id, its centroid and the rows assigned to it. The rows are built in a
    thread, a centroid's floats at a time (`tolist`), so the event loop takes the GIL
    back between two: a generation holds up to 32,768 centroids."""

    def built() -> list[dict[str, Any]]:
        return [
            {
                "org": org,
                "namespace": namespace,
                "vector_class": cls,
                "scope": scope,
                "embedding_model": model,
                "generation": generation,
                "cid": int(cid),
                "centroid": vector.tolist(),
                "rows": int(n),
                "sample_seed": seed,
            }
            for cid, vector, n in zip(ids, np.asarray(matrix, dtype=np.float32), rows, strict=True)
        ]

    await (ch or _default_client()).insert(
        TABLE, await asyncio.to_thread(built), settings=committed_insert_settings()
    )


async def read_generation(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    model: str,
    generation: int,
    ch: CHClient | None = None,
) -> Generation | None:
    """The generation of `model`, read with sequential consistency; None when the table
    holds none of it. Its rows are read whole in one response, under a pool slot like
    any short read rather than one of the stream slots a download holds for as long as
    its reader takes: a generation is bounded (`ivf.clusters_for` caps its clusters times
    their dimensions, about 27 MiB), and a router load that waited behind downloads would
    read its namespace as one cluster."""
    client = ch or get_client()
    params = {**_scope(org, namespace, cls, scope), "model": model, "g": generation}
    with own_write_reads():
        width = await client.query_one(GENERATION_WIDTH, params)
        dim = int((width or {}).get("dim") or 0)
        if not dim:
            return None
        body = await client.raw_bytes(READ_GENERATION, {**params, "dim": dim})
    got = ch_stream.records(body, ch_stream.vector_layout(_ROW, dim))
    if not len(got):
        return None
    ids = got["cid"].astype(np.uint32)
    return Generation(
        ids=ids,
        matrix=got["centroid"].astype(np.float32, order="C"),
        rows=dict(zip(ids.tolist(), got["rows"].tolist(), strict=True)),
    )


async def latest_generation(
    org: str, namespace: str, cls: str, scope: str, *, ch: _CHClient | None = None
) -> int:
    """The newest generation the scope holds, read with sequential consistency; 0 with
    none."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            LATEST_GENERATION, _scope(org, namespace, cls, scope)
        )
    return int((row or {}).get("g") or 0)


async def delete_generations_below(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    generation: int,
    keep: int = 0,
    ch: _CHClient | None = None,
) -> None:
    """Delete every generation of the scope below `generation` but `keep`, of any
    model."""
    await (ch or _default_client()).execute(
        DELETE_GENERATIONS_BELOW,
        params={**_scope(org, namespace, cls, scope), "g": generation, "keep": keep},
    )


async def delete_other_generations(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    generation: int,
    ch: _CHClient | None = None,
) -> None:
    """Delete every generation of the scope but `generation` (every one for 0), of any
    model, on every replica before it returns."""
    await (ch or _default_client()).execute(
        DELETE_OTHER_GENERATIONS,
        params={**_scope(org, namespace, cls, scope), "g": generation},
    )


async def delete_generation(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    generation: int,
    ch: _CHClient | None = None,
) -> None:
    """Delete one generation of the scope, of any model, on every replica before it
    returns."""
    await (ch or _default_client()).execute(
        DELETE_GENERATION, params={**_scope(org, namespace, cls, scope), "g": generation}
    )


async def generation_span(
    org: str, namespace: str, cls: str, scope: str, *, ch: _CHClient | None = None
) -> tuple[int, int]:
    """The oldest and newest generations the scope holds, (0, 0) with none, read with
    sequential consistency: a generation written on another replica just before is
    seen."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            GENERATION_SPAN, _scope(org, namespace, cls, scope)
        )
    return int((row or {}).get("lo") or 0), int((row or {}).get("hi") or 0)


async def has_generation(
    org: str, namespace: str, cls: str, scope: str, generation: int, *, ch: _CHClient | None = None
) -> bool:
    """Whether the scope holds `generation`, of any model, read with sequential
    consistency."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            HAS_GENERATION, {**_scope(org, namespace, cls, scope), "g": generation}
        )
    return row is not None

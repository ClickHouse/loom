"""The statements on `loom.vector_centroids`, the centroids an `ivf` read routes a query
by: one generation of a scope written whole, read back whole, looked for (the restore
drill's check that a restore kept the serving one), and the generations below the
serving one deleted. The namespace erasure's delete is the erasure's own
(`server/erasure/store/steps_memory.py`).

A generation is never changed once written: reads move to it through the scope's
`generation` state row, so a generation is deleted only once that row names a later one
and no read can still route by it (`build.unread_after_ms`). The delete is the writer's
own request: a lightweight `DELETE` of whole generations, which no read waits for, that
never names the serving one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from server.core import ch_stream
from server.core.ch import CHClient, get_client
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client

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
# A row of the generation `g`, of any model, if the scope holds one.
HOLDS_GENERATION: Final = (
    f"SELECT 1 AS held FROM {TABLE} WHERE {_SCOPE} AND generation = {{g:UInt32}} LIMIT 1"
)
# The generations below `g` but `keep`, the serving one (0, which no generation is, for
# none).
DELETE_GENERATIONS_BELOW: Final = (
    f"DELETE FROM {TABLE} WHERE {_SCOPE} AND generation < {{g:UInt32}} "
    "AND generation != {keep:UInt32} SETTINGS lightweight_deletes_sync = 0"
)


@dataclass(frozen=True)
class Generation:
    """One generation as the table holds it, in cluster id order."""

    ids: np.ndarray  # uint32
    matrix: np.ndarray  # float32, one row per id
    rows: dict[int, int]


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
    """The generation of `model`; None when the table holds none of it. Its rows are
    read whole in one response, under a pool slot like any short read rather than one
    of the stream slots a download holds for as long as its reader takes: a generation
    is bounded (`ivf.clusters_for` caps its clusters times their dimensions, about
    27 MiB), and a router load that waited behind downloads would read its namespace as
    one cluster."""
    client = ch or get_client()
    params = {**_scope(org, namespace, cls, scope), "model": model, "g": generation}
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
    """The newest generation the scope holds; 0 with none."""
    row = await (ch or _default_client()).query_one(
        LATEST_GENERATION, _scope(org, namespace, cls, scope)
    )
    return int((row or {}).get("g") or 0)


async def holds_generation(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    generation: int,
    ch: _CHClient | None = None,
) -> bool:
    """Whether the scope holds a row of `generation`, of any model."""
    row = await (ch or _default_client()).query_one(
        HOLDS_GENERATION, {**_scope(org, namespace, cls, scope), "g": generation}
    )
    return row is not None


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

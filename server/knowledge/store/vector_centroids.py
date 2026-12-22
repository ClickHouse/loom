"""The statements on `loom.vector_centroids`, the centroids an `ivf` read routes a query
by: one generation of a scope written whole, read back whole, and the generations below
the serving one deleted. The namespace erasure's delete is the erasure's own
(`server/erasure/store/steps_memory.py`).

A generation is never changed once written: reads move to it through the scope's
`generation` state row, so a generation is deleted only once that row names a later one
and no read can still route by it (`build.unread_after_ms`). The delete is the writer's
own request: a lightweight `DELETE` of whole generations, which no read waits for.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import numpy as np

from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client

TABLE: Final = "loom.vector_centroids"

_SCOPE = (
    "org = {org:String} AND namespace = {ns:String} AND vector_class = {cls:String} "
    "AND scope = {scope:String}"
)
READ_GENERATION: Final = (
    f"SELECT cid, centroid, rows FROM {TABLE} WHERE {_SCOPE} "
    "AND embedding_model = {model:String} AND generation = {g:UInt32} ORDER BY cid"
)
# The newest generation the scope holds, of any model: a build numbers its own above it,
# so a generation written by a build that failed is never written over.
LATEST_GENERATION: Final = f"SELECT max(generation) AS g FROM {TABLE} WHERE {_SCOPE}"
DELETE_GENERATIONS_BELOW: Final = (
    f"DELETE FROM {TABLE} WHERE {_SCOPE} AND generation < {{g:UInt32}} "
    "SETTINGS lightweight_deletes_sync = 0"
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
    cluster id, its centroid and the rows assigned to it."""
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "vector_class": cls,
                "scope": scope,
                "embedding_model": model,
                "generation": generation,
                "cid": int(cid),
                "centroid": [float(v) for v in vector],
                "rows": int(n),
                "sample_seed": seed,
            }
            for cid, vector, n in zip(ids, matrix, rows, strict=True)
        ],
        settings=committed_insert_settings(),
    )


async def read_generation(
    org: str,
    namespace: str,
    cls: str,
    scope: str,
    *,
    model: str,
    generation: int,
    ch: _CHClient | None = None,
) -> Generation | None:
    """The generation of `model`; None when the table holds none of it."""
    found = await (ch or _default_client()).query_all(
        READ_GENERATION,
        params={**_scope(org, namespace, cls, scope), "model": model, "g": generation},
    )
    if not found:
        return None
    return Generation(
        ids=np.fromiter((int(r["cid"]) for r in found), dtype=np.uint32, count=len(found)),
        matrix=np.asarray([r["centroid"] for r in found], dtype=np.float32),
        rows={int(r["cid"]): int(r["rows"]) for r in found},
    )


async def latest_generation(
    org: str, namespace: str, cls: str, scope: str, *, ch: _CHClient | None = None
) -> int:
    """The newest generation the scope holds; 0 with none."""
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
    ch: _CHClient | None = None,
) -> None:
    """Delete every generation of the scope below `generation`, of any model."""
    await (ch or _default_client()).execute(
        DELETE_GENERATIONS_BELOW, params={**_scope(org, namespace, cls, scope), "g": generation}
    )

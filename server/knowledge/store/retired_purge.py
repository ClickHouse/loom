"""The statements of the retired-version purge (`server/knowledge/workers/retired_purge.py`):
the keyset walk over `loom.chunk_supersessions`, which of a batch's documents may lose
their retired versions, the two deletes, and the read that ends a pass while a mutation
of either table is unfinished.

The walk names no org: it is the worker's own, over every namespace, a page at a time
in the table's sort order. Every other statement binds the org and the namespace of
the rows it reads or deletes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from server.core.ch_names import split_table
from server.core.repo_base import _CHClient

# A retired version's key in the side table: (org, namespace, embedding model, address,
# ingestion stamp). The walk's cursor is the last key it read.
Key = tuple[str, str, str, str, int]
# A version inside one namespace, as the deletes bind it.
Version = tuple[str, str, int]

START: Key = ("", "", "", "", 0)

_RETIRED = """
SELECT org, namespace, embedding_model, source_uri, doc_version, superseded_at
FROM loom.chunk_supersessions FINAL
WHERE superseded_at < {cutoff:DateTime}
  AND (org, namespace, embedding_model, source_uri, doc_version)
      > {after:Tuple(String, String, String, String, UInt64)}
ORDER BY org, namespace, embedding_model, source_uri, doc_version
LIMIT {batch:UInt32}
"""

# The documents of a namespace whose retired versions may go: the row exists, its class
# is `imported`, it is live or was deleted before the restore window began, and it was
# stamped before `written_before`. A document of another class, one with no row, one
# deleted inside the window and one written since are not returned.
_PURGEABLE = """
SELECT source_uri
FROM loom.documents FINAL
WHERE org = {org:String} AND namespace = {namespace:String}
  AND source_uri IN {uris:Array(String)}
  AND source_class = 'imported'
  AND (superseded_at IS NULL OR superseded_at < {deleted_before:DateTime})
  AND version < {written_before:UInt64}
"""

_OF_VERSIONS = (
    "WHERE org = {org:String} AND namespace = {namespace:String} "
    "AND (embedding_model, source_uri, doc_version) "
    "IN {rows:Array(Tuple(String, String, UInt64))}"
)
# The statement returns once every replica holds the mask, so the supersession rows
# leave only after no replica serves the version's chunks.
_DELETE_SETTINGS = {"lightweight_deletes_sync": 2}

PURGED_TABLES = ("loom.chunks", "loom.chunk_supersessions")
_UNFINISHED = """
SELECT count() AS n FROM system.mutations
WHERE database = {db:String} AND table IN {tables:Array(String)} AND is_done = 0
"""


async def retired_before(
    ch: _CHClient, cutoff: datetime, after: Key, batch: int
) -> list[dict[str, object]]:
    """The next `batch` versions retired before `cutoff`, in key order after `after`."""
    return await ch.query_all(
        _RETIRED, params={"cutoff": cutoff, "after": tuple(after), "batch": batch}
    )


async def purgeable_documents(
    ch: _CHClient,
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    deleted_before: datetime,
    written_before: int,
) -> set[str]:
    """Which of these addresses hold an imported document that is live, or was deleted
    before `deleted_before`, in a row stamped before `written_before` (a document
    version, epoch nanoseconds). `uris` fits one bound parameter (`ch_params.chunks`)."""
    rows = await ch.query_all(
        _PURGEABLE,
        params={
            "org": org,
            "namespace": namespace,
            "uris": list(uris),
            "deleted_before": deleted_before,
            "written_before": written_before,
        },
    )
    return {str(r["source_uri"]) for r in rows}


async def delete_chunks(
    ch: _CHClient, org: str, namespace: str, versions: Sequence[Version]
) -> None:
    """Mask the chunk rows of these versions. `versions` fits one bound parameter."""
    await ch.execute(
        f"DELETE FROM loom.chunks {_OF_VERSIONS}",
        params={"org": org, "namespace": namespace, "rows": [tuple(v) for v in versions]},
        settings=_DELETE_SETTINGS,
    )


async def delete_supersessions(
    ch: _CHClient, org: str, namespace: str, versions: Sequence[Version]
) -> None:
    """Remove the retirement rows of these versions, whose chunks `delete_chunks` masked
    first: a retirement row removed while its chunks are readable makes them live."""
    await ch.execute(
        f"DELETE FROM loom.chunk_supersessions {_OF_VERSIONS}",
        params={"org": org, "namespace": namespace, "rows": [tuple(v) for v in versions]},
        settings=_DELETE_SETTINGS,
    )


async def unfinished_mutations(ch: _CHClient) -> int:
    """How many mutations of `loom.chunks` and `loom.chunk_supersessions` are unfinished:
    an erasure's, a reclaim's, or a delete of this purge that a replica has yet to apply."""
    db = split_table(PURGED_TABLES[0])[0]
    row = await ch.query_one(
        _UNFINISHED, {"db": db, "tables": [split_table(t)[1] for t in PURGED_TABLES]}
    )
    return int((row or {}).get("n") or 0)

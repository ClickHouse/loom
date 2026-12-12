"""The statements a document write sends to `loom.chunk_terms`, the postings of
loom.chunks. The view `loom.chunk_terms_mv` writes the rows inside each chunk insert;
this module removes them when a write removes its own chunks."""

from __future__ import annotations

from collections.abc import Sequence

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.chunk_terms import CHUNK_ROWS, TERM_ROWS, version_id_sql

# The ids of the versions bound as `{rows:Array(Tuple(String, UInt64))}` in the namespace
# bound as `{ns:String}`. A table-less read computes them and the deletes bind its
# answer: the oldest release Loom runs on takes no array computed inside a delete as the
# set of an `IN`.
_VERSION_IDS = (
    f"arrayMap(r -> {version_id_sql('{ns:String}', 'r.1', 'r.2')}, "
    "{rows:Array(Tuple(String, UInt64))})"
)


async def delete_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the postings of these (source, version) pairs, after their chunks: the
    term rows first and the chunk rows last, so a chunk row stays until its postings are
    gone. The two deletes are not waited for: ClickHouse applies them in the order sent,
    and no caller reads the rows back."""
    if not versions:
        return
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT {_VERSION_IDS} AS ids",
        params={"ns": namespace, "rows": [(u, int(v)) for u, v in versions]},
    )
    params = {"org": org, "ns": namespace, "ids": [int(i) for i in row["ids"]] if row else []}
    for rows in (TERM_ROWS, CHUNK_ROWS):
        await ch.execute(
            "DELETE FROM loom.chunk_terms WHERE org = {org:String} AND namespace = {ns:String} "
            f"AND {rows} AND version_id IN {{ids:Array(UInt64)}} "
            "SETTINGS lightweight_deletes_sync = 0",
            params=params,
        )

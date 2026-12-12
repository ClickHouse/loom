"""The statements a document write sends to `loom.chunk_terms`, the postings of
loom.chunks. The view `loom.chunk_terms_mv` writes the rows inside each chunk insert;
this module removes them when a write removes its own chunks."""

from __future__ import annotations

import logging
from collections.abc import Sequence

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.chunk_terms import CHUNK_ROWS, TERM_ROWS, version_id_sql

log = logging.getLogger(__name__)

# The ids of the versions bound as `{rows:Array(Tuple(String, UInt64))}` in the namespace
# bound as `{ns:String}`. A table-less read computes them and the deletes bind its
# answer: the oldest release Loom runs on takes no array computed inside a delete as the
# set of an `IN`.
_VERSION_IDS = (
    f"arrayMap(r -> {version_id_sql('{ns:String}', 'r.1', 'r.2')}, "
    "{rows:Array(Tuple(String, UInt64))})"
)


def _of_versions(rows: str) -> str:
    """The predicate of one kind of row (`rows`) of the versions bound as
    `{ids:Array(UInt64)}`."""
    return (
        "org = {org:String} AND namespace = {ns:String} "
        f"AND {rows} AND version_id IN {{ids:Array(UInt64)}}"
    )


async def delete_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the postings of these (source, version) pairs, after their chunks: the
    term rows, then the chunk rows once a count finds no term row of the versions. A
    term row carries no writer, so the chunk row is what an erasure of the writer and its
    census find a chunk's words by, and it stays while one of them is stored. The term
    rows' delete is waited for on every replica, since the count reads it back; the
    chunk rows' is not: no caller reads those back."""
    if not versions:
        return
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT {_VERSION_IDS} AS ids",
        params={"ns": namespace, "rows": [(u, int(v)) for u, v in versions]},
    )
    params = {"org": org, "ns": namespace, "ids": [int(i) for i in row["ids"]] if row else []}
    await ch.execute(
        f"DELETE FROM loom.chunk_terms WHERE {_of_versions(TERM_ROWS)} "
        "SETTINGS lightweight_deletes_sync = 2",
        params=params,
    )
    left = await ch.query_one(
        f"SELECT count() AS term_rows FROM loom.chunk_terms WHERE {_of_versions(TERM_ROWS)}",
        params=params,
    )
    if left and int(left["term_rows"]):
        log.warning(
            "knowledge: %d term rows of loom.chunk_terms are stored after their delete; "
            "their chunk rows stay for an erasure to find them",
            int(left["term_rows"]),
        )
        return
    await ch.execute(
        f"DELETE FROM loom.chunk_terms WHERE {_of_versions(CHUNK_ROWS)} "
        "SETTINGS lightweight_deletes_sync = 0",
        params=params,
    )

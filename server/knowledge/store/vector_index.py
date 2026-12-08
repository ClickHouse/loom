"""The statements of a namespace's document vector index: its state rows in
`loom.chunk_vector_state` and the rows a write copies into `loom.chunk_vectors`.

Every state row is written by an `INSERT ... SELECT` that names `now64(3)`: the row's
version is ClickHouse's clock, and the statement's block differs from the last one's. A
row left to the column's default is dropped as a duplicate when the same fact is written
twice (the table deduplicates identical inserted blocks), and a second reset must land.

Every insert into `loom.chunk_vectors` carries `materialize_skip_indexes_on_insert = 0`:
the part is written without its graph, so the statement costs what the chunk insert
beside it costs, and a merge builds the graph. A part without a graph is scanned.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.vector_index import (
    BUILD,
    DROP_PENDING,
    FILL_STARTED_AT,
    FILL_TIME_LIMIT_SECONDS,
    HNSW,
    METHOD,
    RESET,
    RESET_ERASURE,
)
from server.knowledge.store.chunks import SERVED_SQL

# Every insert into the index table: the write waits for its rows, and the graph is
# left to a merge.
INDEX_INSERT_SETTINGS: dict[str, Any] = {
    "async_insert": 0,
    "wait_for_async_insert": 1,
    "materialize_skip_indexes_on_insert": 0,
}

# The newest row of every slot of the org's namespaces: at most three per namespace
# whose method was ever set.
STATE = (
    "SELECT namespace, slot, value, detail, written_at FROM loom.chunk_vector_state FINAL "
    "WHERE org = {org:String}"
)

_STATE_COLUMNS = "(org, namespace, slot, value, detail, actor, written_at)"
# A reset whose newest row is an erasure's with its partition drop to come.
_DROP_PENDING = (
    f"slot = '{RESET}' AND JSONExtractString(detail, 'reason') = '{RESET_ERASURE}' "
    f"AND JSONExtractString(detail, 'drop') = '{DROP_PENDING}'"
)
# One row for each namespace. Only an erasure's own request (it carries `drop`) is
# written over a drop that is still to come: that erasure writes a later reset, and its
# resume finds the namespace by the row left here.
WRITE_RESET = (
    f"INSERT INTO loom.chunk_vector_state {_STATE_COLUMNS} "
    f"SELECT {{org:String}}, ns, '{RESET}', '', {{detail:String}}, {{actor:String}}, now64(3) "
    "FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) "
    "WHERE JSONHas({detail:String}, 'drop') OR ns NOT IN ("
    "SELECT namespace FROM loom.chunk_vector_state FINAL "
    f"WHERE org = {{org:String}} AND {_DROP_PENDING})"
)
# Every namespace of the deployment whose method is `hnsw`: an embedding rebuild
# replaces every index at once. Not over a drop that is still to come, as above.
WRITE_RESET_EVERY_INDEX = (
    f"INSERT INTO loom.chunk_vector_state {_STATE_COLUMNS} "
    f"SELECT org, namespace, '{RESET}', '', {{detail:String}}, {{actor:String}}, now64(3) "
    f"FROM loom.chunk_vector_state FINAL WHERE slot = '{METHOD}' AND value = '{HNSW}' "
    "AND (org, namespace) NOT IN ("
    f"SELECT org, namespace FROM loom.chunk_vector_state FINAL WHERE {_DROP_PENDING})"
)

# The namespaces of the org whose newest reset is an erasure's with its drop to come.
PENDING_DROPS = (
    "SELECT namespace FROM loom.chunk_vector_state FINAL "
    f"WHERE org = {{org:String}} AND {_DROP_PENDING} ORDER BY namespace"
)

# What is left of a fill statement's time limit since the newest fill start a `build`
# row of these namespaces recorded, in milliseconds, on ClickHouse's clock. A fill
# start that cannot be read waits the whole limit.
_LIMIT_MS = FILL_TIME_LIMIT_SECONDS * 1000
FILL_WAIT = (
    "WITH parseDateTime64BestEffortOrNull("
    f"JSONExtractString(detail, '{FILL_STARTED_AT}'), 3, 'UTC') AS started "
    f"SELECT max(multiIf(NOT JSONHas(detail, '{FILL_STARTED_AT}'), 0, "
    f"started IS NULL, {_LIMIT_MS}, least({_LIMIT_MS}, greatest(0, {_LIMIT_MS} - "
    "dateDiff('millisecond', assumeNotNull(started), now64(3, 'UTC')))))) AS wait_ms "
    "FROM loom.chunk_vector_state FINAL "
    f"WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND slot = '{BUILD}'"
)

_INDEX_COLUMNS = (
    "(org, namespace, embedding_model, source_uri, chunk_idx, doc_version, "
    "agent, user_id, session_id, embedding)"
)
# Rows of the index's model and width only: ClickHouse refuses a whole insert that
# carries a vector of another width.
_INDEXABLE = (
    "embedding_model = {model:String} AND embedding_dim = {dim:UInt16} "
    "AND length(embedding) = {dim:UInt16}"
)

# The index rows of the chunks `chunks.copy_revision` copies, under the key the copy
# gives them. One row per key: a key is in a partition once.
COPY_REVISION = (
    f"INSERT INTO loom.chunk_vectors {_INDEX_COLUMNS} "
    "SELECT org, {to_ns:String}, embedding_model, source_uri, chunk_idx, {to_v:UInt64}, "
    "agent, user_id, session_id, embedding FROM loom.chunks "
    "WHERE org = {org:String} AND source_uri = {uri:String} AND namespace = {ns:String} "
    f"AND {SERVED_SQL} AND {_INDEXABLE} LIMIT 1 BY chunk_idx"
)

# The index rows of a document's ingestions that hold none yet: a version retired
# before its namespace took the method has no row, and one written under it kept its
# row when it was retired. A chunk an erasure stamped is not copied.
FILL_VERSIONS = (
    f"INSERT INTO loom.chunk_vectors {_INDEX_COLUMNS} "
    "SELECT org, namespace, embedding_model, source_uri, chunk_idx, doc_version, "
    "agent, user_id, session_id, embedding FROM loom.chunks "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
    "AND doc_version IN {vs:Array(UInt64)} AND doc_superseded_at IS NULL "
    f"AND {_INDEXABLE} AND (chunk_idx, doc_version) NOT IN ("
    "SELECT chunk_idx, doc_version FROM loom.chunk_vectors "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND source_uri = {uri:String}) "
    "LIMIT 1 BY chunk_idx, doc_version"
)


async def read_state(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The newest row of every slot of the org's namespaces."""
    return await (ch or _default_client()).query_all(STATE, params={"org": org})


async def write_reset(
    org: str,
    namespaces: Sequence[str],
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """One `reset` row for each namespace, at ClickHouse's clock."""
    if not namespaces:
        return
    await (ch or _default_client()).execute(
        WRITE_RESET,
        params={"org": org, "ns": list(namespaces), "detail": detail, "actor": actor},
    )


async def write_reset_every_index(*, detail: str, actor: str, ch: _CHClient | None = None) -> None:
    """One `reset` row for every namespace of the deployment whose method is `hnsw`."""
    await (ch or _default_client()).execute(
        WRITE_RESET_EVERY_INDEX, params={"detail": detail, "actor": actor}
    )


async def pending_drops(org: str, *, ch: _CHClient | None = None) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come."""
    rows = await (ch or _default_client()).query_all(PENDING_DROPS, params={"org": org})
    return [str(r["namespace"]) for r in rows]


async def fill_wait_seconds(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> float:
    """How long until no fill statement of these namespaces' builds can still commit;
    0.0 with no `build` row or none that filled inside the limit."""
    if not namespaces:
        return 0.0
    row = await (ch or _default_client()).query_one(
        FILL_WAIT, params={"org": org, "ns": list(namespaces)}
    )
    return int((row or {}).get("wait_ms") or 0) / 1000


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The index rows of a chunk batch."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        "loom.chunk_vectors", rows, settings=INDEX_INSERT_SETTINGS
    )


async def copy_revision_rows(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    model: str,
    dim: int,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of the chunks `chunks.copy_revision` copies into `to_namespace` at
    `to_version`, inside ClickHouse: no vector passes through the process."""
    await (ch or _default_client()).execute(
        COPY_REVISION,
        params={
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "rev": revision,
            "v": upto_version,
            "to_ns": to_namespace,
            "to_v": to_version,
            "model": model,
            "dim": dim,
        },
        settings=INDEX_INSERT_SETTINGS,
    )


async def fill_versions(
    org: str,
    namespace: str,
    source_uri: str,
    versions: Sequence[int],
    *,
    model: str,
    dim: int,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of these ingestions of a document that hold none yet, inside
    ClickHouse. Run again, it inserts nothing."""
    if not versions:
        return
    await (ch or _default_client()).execute(
        FILL_VERSIONS,
        params={
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "vs": list(versions),
            "model": model,
            "dim": dim,
        },
        settings=INDEX_INSERT_SETTINGS,
    )

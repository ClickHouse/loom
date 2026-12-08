"""The statements of a namespace's document vector index: its state rows in
`loom.chunk_vector_state` and the rows a write copies into `loom.chunk_vectors`.

Every state row is written by an `INSERT ... SELECT` that names its version: the later
of `now64(3)`, the clock of the replica that runs the statement, and one millisecond
after the slot's newest row, which the statement reads with sequential consistency. A
slot's rows therefore order as they were written, whichever replica wrote each, and the
statement's block differs from the last one's. The order holds where that read sees
every acknowledged insert: on a self-hosted replicated cluster it can miss a row another
replica wrote, and `loom doctor`'s `replica_consistency` line warns. A row left to the
column's default is dropped as a duplicate when the same fact is written twice (the
table deduplicates identical inserted blocks), and a second reset must land.

Every insert into `loom.chunk_vectors` carries `materialize_skip_indexes_on_insert = 0`:
the part is written without its graph, so the statement costs what the chunk insert
beside it costs, and a merge builds the graph. A part without a graph is scanned.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl
from server.knowledge.domain.vector_index import (
    BUILD,
    DROP_PENDING,
    FILL_STARTED_AT,
    FILL_TIME_LIMIT_SECONDS,
    HNSW,
    INDEX_COLUMNS,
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
# An erasure's reset whose partition drop is still to come, by its `detail`.
_PENDING_DETAIL = (
    f"JSONExtractString(detail, 'reason') = '{RESET_ERASURE}' "
    f"AND JSONExtractString(detail, 'drop') = '{DROP_PENDING}'"
)
# A reset whose newest row is an erasure's with its partition drop to come.
_DROP_PENDING = f"slot = '{RESET}' AND {_PENDING_DETAIL}"
# A reset's version, never older than the slot's newest row: `newest` is that row's
# time, and the epoch for a namespace that holds no reset. A reset run on a replica
# whose clock is behind the one that wrote the row before it still replaces that row.
_NEXT_VERSION = "greatest(now64(3), newest + toIntervalMillisecond(1))"
# The statement's read of the slot's newest row sees a row another replica wrote.
STATE_WRITE_SETTINGS: dict[str, Any] = {"select_sequential_consistency": 1}
# One row for each namespace. Only an erasure's own request (it carries `drop`) is
# written over a drop that is still to come: that erasure writes a later reset, and its
# resume finds the namespace by the row left here.
WRITE_RESET = (
    f"INSERT INTO loom.chunk_vector_state {_STATE_COLUMNS} "
    f"SELECT {{org:String}}, ns, '{RESET}', '', {{detail:String}}, {{actor:String}}, "
    f"{_NEXT_VERSION} "
    "FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) AS asked LEFT JOIN ("
    f"SELECT namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
    "FROM loom.chunk_vector_state FINAL "
    f"WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND slot = '{RESET}'"
    ") AS held ON held.namespace = asked.ns "
    "WHERE JSONHas({detail:String}, 'drop') OR NOT pending"
)
# Every namespace of the deployment whose method is `hnsw`: an embedding rebuild
# replaces every index at once. Not over a drop that is still to come, as above.
WRITE_RESET_EVERY_INDEX = (
    f"INSERT INTO loom.chunk_vector_state {_STATE_COLUMNS} "
    f"SELECT indexed.org, indexed.namespace, '{RESET}', '', {{detail:String}}, "
    f"{{actor:String}}, {_NEXT_VERSION} "
    "FROM (SELECT org, namespace FROM loom.chunk_vector_state FINAL "
    f"WHERE slot = '{METHOD}' AND value = '{HNSW}') AS indexed LEFT JOIN ("
    f"SELECT org, namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
    f"FROM loom.chunk_vector_state FINAL WHERE slot = '{RESET}'"
    ") AS held ON held.org = indexed.org AND held.namespace = indexed.namespace "
    "WHERE NOT pending"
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

_INDEX_COLUMNS = f"({', '.join(INDEX_COLUMNS)})"
# Rows of another model, or of another width than the index's, get no index row: a
# partition holds one model, and a part that holds a vector of another width cannot be
# merged into a part with a graph.
_INDEXABLE = (
    "embedding_model = {model:String} AND embedding_dim = {dim:UInt16} "
    "AND length(embedding) = {dim:UInt16}"
)

# The index rows of the chunks `chunks.copy_revision` copies, under the key the copy
# gives them. One row per key: a key is in a partition once. The copy gives every live
# ingestion of the revision the same version, so a chunk two of them hold (two writes
# of the source that raced, until the overtaken one is retired) is one key: its row is
# the newer ingestion's, the one that stays live where the chunks came from.
COPY_REVISION = (
    f"INSERT INTO loom.chunk_vectors {_INDEX_COLUMNS} "
    "SELECT org, {to_ns:String}, embedding_model, source_uri, chunk_idx, {to_v:UInt64}, "
    "agent, user_id, session_id, embedding FROM loom.chunks "
    "WHERE org = {org:String} AND source_uri = {uri:String} AND namespace = {ns:String} "
    f"AND {SERVED_SQL} AND {_INDEXABLE} "
    "ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx"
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


async def declared_width(*, ch: _CHClient | None = None) -> int:
    """The vector width the index of `loom.chunk_vectors` is declared for; 0 when the
    table holds no such index."""
    row = await (ch or _default_client()).query_one(
        vector_index_ddl.DECLARED,
        {"table": vector_index_ddl.INDEX_TABLE, "name": vector_index_ddl.INDEX_NAME},
    )
    return vector_index_ddl.declared_width(str(row["type_full"])) if row else 0


async def write_reset(
    org: str,
    namespaces: Sequence[str],
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """One `reset` row for each namespace, newer than the reset the namespace holds."""
    if not namespaces:
        return
    await (ch or _default_client()).execute(
        WRITE_RESET,
        params={"org": org, "ns": list(namespaces), "detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def write_reset_every_index(*, detail: str, actor: str, ch: _CHClient | None = None) -> None:
    """One `reset` row for every namespace of the deployment whose method is `hnsw`."""
    await (ch or _default_client()).execute(
        WRITE_RESET_EVERY_INDEX,
        params={"detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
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

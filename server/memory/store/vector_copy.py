"""The statements of memory's coded copies, `loom.memory_ivf` (memory versions, both
legs) and `loom.memory_chunk_ivf` (chunk rows): the rows a write copies, the back-fill
from the base table, a search's clustered candidate read, the reads and writes of the
`ivf` build (`server/memory/app/vector_ivf_build.py`), and the keyed deletes of the rows
it moves and of dead rows (`vector_copy` in the memory domain). The centroids are core's
(`server/core/vectors/index/vector_centroids.py`), and so are the statements on
`loom.memory_vector_state`.

A write files every copy row in the fresh tier (`cid` 0), which every read probes, and
the build moves it into its clusters (`rewrite_rows`, `moved`): no write assigns by a
generation a read may have stopped routing by. A row takes the band of its namespace's
copy (`band`, which places it through the table's `part_key` default): a write and the
back-fill file it under the band its state row names, and the build's moves take every
row of the namespace into the band, a row of another band (one written before the copy
took it, or by a build that writes none) as a row of no cluster. No read names the
band. The candidate read names the namespace's primary key prefix (`org`, `namespace`,
`embedding_model`, then `scope` and `set_id`) before the probed clusters, so ClickHouse
reads only their granules.

A row a revision or a tombstone replaced stays in its cluster until the build deletes it
by key (`dead_keys`, `delete_dead`): the keyed read of the base table's live heads drops
what such a row proposes meanwhile. The dead keys are read in key order after the last
batch's, so no delete names a key twice whether or not the one before was applied yet.
A fill's delete is applied before it returns, so the training after it samples no dead
row; the audit's with `lightweight_deletes_sync = 0`. Every other delete here is
synchronous, so the next read of the build no longer finds the rows it named.

A derived shadow's memories are copied in their label sets (`set_id`, the fill's
`vi.copy_set_id_sql`), so each set is a key range of the shadow's rows and each of its
clusters one inside it: the build of its clusters (`server/memory/app/shadow_clusters.py`)
samples, moves and checks one set at a time, and a search reads set 0 and each set the
reader holds, each whole or within the clusters the query routes to
(`shadow_candidates`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

import numpy as np

from server.core import ch_params, ch_stream
from server.core.ch import CHClient, get_client, statement_timeout
from server.core.datetimes import as_aware_utc
from server.core.hashing import hash_text
from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index.copy_fill import FILL_SET_ID
from server.core.vectors.index.domain import FILL_SECONDS, SOURCE_SETTINGS
from server.core.vectors.search_settings import vector_search_settings
from server.memory.domain.chunk_vector_index import COPIED_COLUMNS as CHUNK_COPIED
from server.memory.domain.vector_copy import CHUNK_COPY_TABLE, COPY_TABLE
from server.memory.domain.vector_index import COPIED_COLUMNS
from server.memory.store import chunk_vector_index, copy_writes, index_store
from server.memory.store import vector_index as fact_index

_OF_COPY = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_OF_SOURCE = "org = {org:String} AND namespace = {ns:String}"
# The keys of the dead-row audit one read returns, and one delete names at most.
# not a setting: it bounds a statement (`DEAD_BATCH_KEYS` keys of five columns)
DEAD_BATCH_KEYS: Final = 10_000
# What the audit's dead-row delete is sent with: applied after it answers.
_UNSYNCED: Final = {"lightweight_deletes_sync": 0}
# What the build's reads of a copy allow, as a fill does.
_BUILD_READ: Final = {"max_execution_time": FILL_SECONDS}
_SAMPLE_ROW: Final = (("cid", "<u4"), ("v", ch_stream.VECTOR))
# The rows of a generation's id range in the namespace's band.
_IN_RANGE = "cid BETWEEN {lo:UInt32} AND {hi:UInt32} AND band = {band:UInt32}"


class Copy(NamedTuple):
    """One copy's statements, which the build sends the same way for both, and how its
    rows read back."""

    table: str
    # Whether its statements name a scope (`{scope}`) and a leg: `memory_ivf`'s.
    scoped: bool
    # A row's key as statements compare it, and as they return it (`key_of`).
    key: str
    key_select: str
    key_type: str
    # The candidate read of a search, before its `SETTINGS`, and the same read of every
    # cluster, a recall check's reference.
    candidates: str
    every_cluster: str
    # The back-fill: how many rows a range of the base table's heads lacks, and the
    # insert of at most `rows` of them, in the fresh tier under `{band}`.
    missing: str
    fill: str
    # The rows of no cluster of a generation's id range in the band `{band}`, in key
    # order.
    rewrite_rows: str
    # Of a batch's keys, those that hold a row in the id range and the band already.
    held_in_range: str
    # The delete of moved rows by key, former cluster and former band.
    delete_moved: str
    # The rows of each cluster.
    cluster_sizes: str
    # A training sample: `take` in `of` rows by the key's hash.
    sample: str
    # A recall check's sampled stored vectors and their exact neighbours.
    recall_sample: str
    exact_neighbours: str
    # The copy's rows and its dead rows, in one read.
    counts: str
    # The dead rows' keys in key order after `{after}`, and their delete.
    dead_keys: str
    delete_dead: str
    # The delete of the namespace's rows of every model.
    delete_namespace: str
    # A row's key as `key` compares it, from a statement's row; what a candidate read
    # proposes of a row; a dead row's key as `dead_keys` returns it, and a key below
    # every one.
    key_of: Callable[[Mapping[str, Any]], tuple[Any, ...]]
    candidate_key: Callable[[Mapping[str, Any]], tuple[Any, ...]]
    dead_key: Callable[[Mapping[str, Any]], tuple[Any, ...]]
    first_dead: tuple[Any, ...]
    # The back-fill's walk of the base table, as its index's build walks it: a cursor as
    # the statements bind it (the start for ''), and the cursor a batch ends at.
    parse_cursor: Callable[[str], tuple[Any, ...]]
    walk_end: Callable[..., Awaitable[tuple[str, bool]]]


def _settings(values: Mapping[str, Any]) -> str:
    return index_store.settings_clause(values)


# --- `loom.memory_ivf` ---

# A version's key, which its value row and its key row share; the scope as text.
_VERSION = "toString(scope), agent, user_id, session_id, memory_key, version"
_FACT_KEY = f"{_VERSION}, toString(leg)"
_FACT_KEY_SELECT = (
    "toString(scope) AS scope_name, agent, user_id, session_id, memory_key, version, "
    "toString(leg) AS leg_name"
)
_FACT_KEY_TYPE = "Tuple(String, String, String, String, String, UInt64, String)"
# The servable heads of the model whose value vector is of its row's width: the row
# predicate (`vector_index.servable`), as the index's fill reads it.
_FACT_HEADS = f"{fact_index.SERVABLE} AND embedding_dim > 0 AND length(embedding) = embedding_dim"
_KEY_OF_WIDTH = (
    "memory_key_embedding_dim = embedding_dim AND length(memory_key_embedding) = embedding_dim"
)
_FACT_MISSING_ROWS = (
    "FROM loom.memory_embeddings FINAL ARRAY JOIN "
    f"arrayFilter(l -> l = 'value' OR ({_KEY_OF_WIDTH}), ['value', 'key']) AS leg_name "
    f"WHERE {_OF_SOURCE} AND {fact_index.RANGE} AND {_FACT_HEADS} "
    f"AND ({_VERSION}, leg_name) NOT IN ("
    f"SELECT {_FACT_KEY} FROM {COPY_TABLE} WHERE {_OF_COPY} AND {fact_index.RANGE})"
)
_FACT_PLAIN = ", ".join(c for c in (*COPIED_COLUMNS, *STAMP_COLUMNS) if c != "embedding")
_FACT_COLUMNS = (
    "org, namespace, embedding_model, scope, set_id, band, leg, agent, user_id, session_id, "
    "memory_key, version, created_at, retention_days, org_retention_days, warm_days"
)
_PROBED = " AND cid IN {cids:Array(UInt32)}"


def _fact_candidates(probed: str) -> str:
    """The candidates of the scope's rows of both legs nearest to the query, one per
    memory key, with the nearer of its rows' distances and how many rows it holds among
    them: of the clusters `{cids}` names with `probed`, else of every one."""
    return (
        "SELECT agent, user_id, session_id, memory_key, min(distance) AS distance, "
        "count() AS n FROM (SELECT agent, user_id, session_id, memory_key, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
        f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} AND set_id = 0"
        f"{probed} ORDER BY distance ASC LIMIT {{c:UInt32}}) "
        "GROUP BY agent, user_id, session_id, memory_key "
        "ORDER BY distance ASC, agent, user_id, session_id, memory_key"
    )


def _fact_scope_rows(terms: Sequence[str] = ()) -> str:
    """The value rows of one scope that every one of `terms` keeps: the rows its
    clusters propose keys from, which a search weighs the share its narrowing terms keep
    against, and a write's conflict read the share its writer's user or session keeps,
    as `vector_index._scope_rows` does for a graph."""
    kept = "".join(f" AND {t}" for t in terms)
    return (
        f"SELECT count() AS n FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} "
        f"AND leg = 'value'{kept} {_settings(index_store.COUNT_TIME)}"
    )


# A search's read of the probed clusters, and a recall check's reference read of every
# cluster.
FACT_CANDIDATES: Final = _fact_candidates(_PROBED)
# A write's conflict read: the scope's value rows of the probed clusters nearest to the
# query, one row each, nearest first. The check weighs value vectors alone and keeps each
# key's nearest row itself (`memory_vector_leg.peer_keys`). `leg` follows the probed
# clusters in the sort key, so the read leaves the key rows' granules out.
FACT_VALUES: Final = (
    "SELECT agent, user_id, session_id, memory_key, 'value' AS leg_name, "
    "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
    f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} AND set_id = 0"
    f"{_PROBED} AND leg = 'value' ORDER BY distance ASC LIMIT {{c:UInt32}}"
)
_FACT_LIVE = (
    f"SELECT {_VERSION} FROM loom.memory_embeddings FINAL "
    f"WHERE {_OF_SOURCE} AND {fact_index.SERVABLE}"
)
_FACT_DEAD = f"({_VERSION}) NOT IN ({_FACT_LIVE})"
# A dead row's key within its scope.
_FACT_DEAD_KEY = "agent, user_id, session_id, memory_key, version"
_FACT_HASH = f"cityHash64({_FACT_KEY}, {{seed:UInt64}})"


def _fact_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A `memory_ivf` row's key (`_FACT_KEY`), from its columns or its `key_select`."""
    return (
        str(row.get("scope_name", row.get("scope"))),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        int(row["version"]),
        str(row.get("leg_name", row.get("leg"))),
    )


# A memory key a graph or a copy proposes: (agent, user_id, session_id, memory_key).
FactKey = tuple[str, str, str, str]


def fact_key(row: Mapping[str, Any]) -> FactKey:
    """The memory key of a candidate row of a graph or a copy: what a `memory_ivf`
    candidate read proposes."""
    return (str(row["agent"]), str(row["user_id"]), str(row["session_id"]), str(row["memory_key"]))


def _fact_dead_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A dead `memory_ivf` row's key within its scope (`_FACT_DEAD_KEY`)."""
    return (*fact_key(row), int(row["version"]))


FACTS: Final = Copy(
    table=COPY_TABLE,
    scoped=True,
    key=_FACT_KEY,
    key_select=_FACT_KEY_SELECT,
    key_type=_FACT_KEY_TYPE,
    candidates=FACT_CANDIDATES,
    every_cluster=_fact_candidates(""),
    missing=f"SELECT count() AS n {_FACT_MISSING_ROWS}",
    fill=(
        f"INSERT INTO {COPY_TABLE} ({_FACT_PLAIN}, embedding, leg, set_id, cid, band) "
        f"SELECT {_FACT_PLAIN}, if(leg_name = 'key', memory_key_embedding, embedding) AS vector, "
        f"leg_name, {FILL_SET_ID}, 0, {{band:UInt32}} {_FACT_MISSING_ROWS} LIMIT {{rows:UInt32}}"
    ),
    rewrite_rows=(
        f"SELECT {_FACT_COLUMNS}, cid, CAST(embedding AS Array(Float32)) AS embedding "
        f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND NOT ({_IN_RANGE}) "
        f"AND length(embedding) = {{dim:UInt32}} ORDER BY cid, {_FACT_KEY} LIMIT {{n:UInt32}}"
    ),
    held_in_range=(
        f"SELECT {_FACT_KEY_SELECT} FROM {COPY_TABLE} WHERE {_OF_COPY} AND {_IN_RANGE} "
        f"AND ({_FACT_KEY}) IN {{keys:Array({_FACT_KEY_TYPE})}}"
    ),
    delete_moved=(
        f"DELETE FROM {COPY_TABLE} WHERE {_OF_COPY} AND (cid, band, {_FACT_KEY}) IN {{moved:"
        "Array(Tuple(UInt32, UInt32, String, String, String, String, String, UInt64, String))}"
    ),
    cluster_sizes=f"SELECT cid, count() AS n FROM {COPY_TABLE} WHERE {_OF_COPY} GROUP BY cid",
    sample=(
        f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
        f"WHERE {_OF_COPY} AND length(embedding) = {{dim:UInt32}} "
        f"AND {_FACT_HASH} % {{of:UInt64}} < {{take:UInt64}} LIMIT {{n:UInt32}}"
    ),
    recall_sample=(
        f"SELECT {_FACT_KEY_SELECT}, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
        f"WHERE {_OF_COPY} AND set_id = 0 AND leg = {{leg:String}} "
        f"AND length(embedding) = {{dim:UInt32}} AND NOT {_FACT_DEAD} "
        f"ORDER BY {_FACT_HASH} LIMIT {{n:UInt32}}"
    ),
    exact_neighbours=(
        "SELECT agent, user_id, session_id, memory_key, min(distance) AS distance FROM ("
        "SELECT agent, user_id, session_id, memory_key, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
        f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} AND set_id = 0 "
        "AND (agent, user_id, session_id, memory_key) != "
        "({of_agent:String}, {of_user:String}, {of_session:String}, {of_key:String}) "
        "ORDER BY distance ASC LIMIT {c:UInt32}) "
        "GROUP BY agent, user_id, session_id, memory_key "
        "ORDER BY distance ASC, agent, user_id, session_id, memory_key LIMIT {k:UInt32}"
    ),
    counts=(
        f"SELECT count() AS n, countIf({_FACT_DEAD}) AS dead FROM {COPY_TABLE} "
        f"WHERE {_OF_COPY} {_settings(SOURCE_SETTINGS)}"
    ),
    dead_keys=(
        f"SELECT {_FACT_DEAD_KEY} FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} "
        f"AND ({_FACT_DEAD_KEY}) > {{after:Tuple(String, String, String, String, UInt64)}} "
        f"AND {_FACT_DEAD} GROUP BY {_FACT_DEAD_KEY} ORDER BY {_FACT_DEAD_KEY} "
        f"LIMIT {DEAD_BATCH_KEYS} {_settings(SOURCE_SETTINGS)}"
    ),
    delete_dead=(
        f"DELETE FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} "
        f"AND ({_FACT_DEAD_KEY}) IN {{dead:Array(Tuple(String, String, String, String, UInt64))}}"
    ),
    delete_namespace=(
        f"DELETE FROM {COPY_TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    ),
    key_of=_fact_key,
    candidate_key=fact_key,
    dead_key=_fact_dead_key,
    # below every key: no memory key is empty
    first_dead=("", "", "", "", 0),
    parse_cursor=fact_index.parse_cursor,
    walk_end=fact_index.batch_end,
)


# --- `loom.memory_chunk_ivf` ---

_ROW = "session_id, chunk_index, content_sha256, created_at"
_CHUNK_KEY = "session_id, chunk_index, toString(content_sha256), toUInt32(created_at)"
_CHUNK_KEY_SELECT = (
    "session_id, chunk_index, toString(content_sha256) AS sha, toUInt32(created_at) AS version"
)
_CHUNK_KEY_TYPE = "Tuple(String, UInt32, String, UInt32)"
_CHUNK_HEADS = (
    "tombstoned_at IS NULL AND embedding_model = {model:String} AND embedding_dim > 0 "
    "AND length(embedding) = embedding_dim"
)
_CHUNK_MISSING_ROWS = (
    f"FROM loom.memory_chunks FINAL WHERE {_OF_SOURCE} AND {chunk_vector_index.RANGE} "
    f"AND {_CHUNK_HEADS} AND ({_ROW}) NOT IN ("
    f"SELECT {_ROW} FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND {chunk_vector_index.RANGE})"
)
_CHUNK_PLAIN = ", ".join(CHUNK_COPIED)
_CHUNK_COLUMNS = (
    "org, namespace, embedding_model, set_id, band, agent, user_id, session_id, chunk_index, "
    "content_sha256, created_at"
)


def _chunk_candidates(probed: str) -> str:
    """The chunk rows nearest to the query, one per chunk key, as `_fact_candidates`."""
    return (
        "SELECT session_id, chunk_index, toString(content_sha256) AS sha, "
        "min(distance) AS distance, count() AS n "
        "FROM (SELECT session_id, chunk_index, content_sha256, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
        f"FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND set_id = 0"
        f"{probed} ORDER BY distance ASC LIMIT {{c:UInt32}}) "
        "GROUP BY session_id, chunk_index, content_sha256 "
        "ORDER BY distance ASC, session_id, chunk_index, sha"
    )


CHUNK_CANDIDATES: Final = _chunk_candidates(_PROBED)
# The namespace's chunk copy rows, and those a search's identity terms keep, as
# `chunk_vector_index.INDEX_ROWS` and `kept_sql` count a graph's.
CHUNK_ROWS: Final = (
    f"SELECT count() AS n FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} "
    f"{_settings(index_store.COUNT_TIME)}"
)
_CHUNK_LIVE = (
    f"SELECT {_ROW} FROM loom.memory_chunks FINAL WHERE {_OF_SOURCE} AND tombstoned_at IS NULL"
)
_CHUNK_DEAD = f"({_ROW}) NOT IN ({_CHUNK_LIVE})"
_CHUNK_HASH = f"cityHash64({_CHUNK_KEY}, {{seed:UInt64}})"


def _chunk_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A `memory_chunk_ivf` row's key (`_CHUNK_KEY`), from its columns or its
    `key_select`. The driver hands the FixedString hash back as bytes, and `created_at`
    as naive UTC, whatever the process's zone."""
    created = row.get("version", row.get("created_at"))
    version = (
        int(as_aware_utc(created).timestamp()) if isinstance(created, datetime) else int(created)
    )
    sha = hash_text(row.get("sha", row.get("content_sha256")))
    return (str(row["session_id"]), int(row["chunk_index"]), sha, version)


def _chunk(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What a `memory_chunk_ivf` candidate read proposes: a chunk (session, index,
    hash)."""
    return (str(row["session_id"]), int(row["chunk_index"]), str(row["sha"]))


CHUNKS: Final = Copy(
    table=CHUNK_COPY_TABLE,
    scoped=False,
    key=_CHUNK_KEY,
    key_select=_CHUNK_KEY_SELECT,
    key_type=_CHUNK_KEY_TYPE,
    candidates=CHUNK_CANDIDATES,
    every_cluster=_chunk_candidates(""),
    missing=f"SELECT count() AS n {_CHUNK_MISSING_ROWS}",
    fill=(
        f"INSERT INTO {CHUNK_COPY_TABLE} ({_CHUNK_PLAIN}, set_id, cid, band) "
        f"SELECT {_CHUNK_PLAIN}, 0, 0, {{band:UInt32}} {_CHUNK_MISSING_ROWS} "
        "LIMIT {rows:UInt32}"
    ),
    rewrite_rows=(
        f"SELECT {_CHUNK_COLUMNS}, cid, CAST(embedding AS Array(Float32)) AS embedding "
        f"FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND NOT ({_IN_RANGE}) "
        f"AND length(embedding) = {{dim:UInt32}} ORDER BY cid, {_CHUNK_KEY} LIMIT {{n:UInt32}}"
    ),
    held_in_range=(
        f"SELECT {_CHUNK_KEY_SELECT} FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND {_IN_RANGE} "
        f"AND ({_CHUNK_KEY}) IN {{keys:Array({_CHUNK_KEY_TYPE})}}"
    ),
    delete_moved=(
        f"DELETE FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND (cid, band, {_CHUNK_KEY}) IN "
        "{moved:Array(Tuple(UInt32, UInt32, String, UInt32, String, UInt32))}"
    ),
    cluster_sizes=(
        f"SELECT cid, count() AS n FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} GROUP BY cid"
    ),
    sample=(
        f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {CHUNK_COPY_TABLE} "
        f"WHERE {_OF_COPY} AND length(embedding) = {{dim:UInt32}} "
        f"AND {_CHUNK_HASH} % {{of:UInt64}} < {{take:UInt64}} LIMIT {{n:UInt32}}"
    ),
    recall_sample=(
        f"SELECT {_CHUNK_KEY_SELECT}, CAST(embedding AS Array(Float32)) AS v "
        f"FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND set_id = 0 "
        f"AND length(embedding) = {{dim:UInt32}} AND NOT {_CHUNK_DEAD} "
        f"ORDER BY {_CHUNK_HASH} LIMIT {{n:UInt32}}"
    ),
    exact_neighbours=(
        "SELECT session_id, chunk_index, toString(content_sha256) AS sha, "
        "min(distance) AS distance FROM (SELECT session_id, chunk_index, content_sha256, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
        f"FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND set_id = 0 "
        "AND (session_id, chunk_index, toString(content_sha256)) != "
        "({of_session:String}, {of_index:UInt32}, {of_sha:String}) "
        "ORDER BY distance ASC LIMIT {c:UInt32}) "
        "GROUP BY session_id, chunk_index, content_sha256 "
        "ORDER BY distance ASC, session_id, chunk_index, sha LIMIT {k:UInt32}"
    ),
    counts=(
        f"SELECT count() AS n, countIf({_CHUNK_DEAD}) AS dead FROM {CHUNK_COPY_TABLE} "
        f"WHERE {_OF_COPY} {_settings(SOURCE_SETTINGS)}"
    ),
    dead_keys=(
        f"SELECT {_CHUNK_KEY_SELECT} FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} "
        f"AND ({_CHUNK_KEY}) > {{after:{_CHUNK_KEY_TYPE}}} AND {_CHUNK_DEAD} "
        "GROUP BY session_id, chunk_index, content_sha256, created_at "
        "ORDER BY session_id, chunk_index, sha, version "
        f"LIMIT {DEAD_BATCH_KEYS} {_settings(SOURCE_SETTINGS)}"
    ),
    delete_dead=(
        f"DELETE FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} "
        f"AND ({_CHUNK_KEY}) IN {{dead:Array({_CHUNK_KEY_TYPE})}}"
    ),
    delete_namespace=(
        f"DELETE FROM {CHUNK_COPY_TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    ),
    key_of=_chunk_key,
    candidate_key=_chunk,
    dead_key=_chunk_key,
    # below every key: no content hash is empty
    first_dead=("", 0, "", 0),
    parse_cursor=chunk_vector_index.parse_cursor,
    walk_end=chunk_vector_index.batch_end,
)


# --- A search's reads ---


async def candidates(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    vector: Sequence[float],
    cids: Sequence[int] | None,
    count: int,
    multiplier: float | None,
    seconds: float,
    scope: str = "",
    exact: bool = False,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """The keys of the `count` copy rows of the clusters `cids` nearest to `vector`, one
    per key, nearest first, each with its distance and its rows among them (`n`): codes
    first, with a shortlist of `count` x `multiplier`, or at full precision for `exact`
    or a copy without the codec, rescored from the same column. For `memory_ivf` the
    rows of `scope`. None for `cids` reads every cluster (a recall check's reference, or
    a copy read as one cluster). The read has `seconds`, in ClickHouse and in this
    process."""
    sql = copy.every_cluster if cids is None else copy.candidates
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "q": list(vector)}
    if copy.scoped:
        params["scope"] = scope
    return await _nearest(
        sql,
        copy.table,
        params,
        cids=cids,
        count=count,
        multiplier=multiplier,
        quantized=False if exact else None,
        seconds=seconds,
        ch=ch,
    )


async def value_rows(
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    vector: Sequence[float],
    cids: Sequence[int],
    count: int,
    multiplier: float | None,
    seconds: float,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """The scope's `count` value rows of `loom.memory_ivf` nearest to `vector`
    themselves, one row each with its leg, nearest first, of the clusters `cids`
    (`FACT_VALUES`): a write's conflict read, codes first with a shortlist of `count` x
    `multiplier`. The read has `seconds`, in ClickHouse and in this process."""
    params = {"org": org, "ns": namespace, "model": model, "scope": scope, "q": list(vector)}
    return await _nearest(
        FACT_VALUES,
        COPY_TABLE,
        params,
        cids=cids,
        count=count,
        multiplier=multiplier,
        quantized=None,
        seconds=seconds,
        ch=ch,
    )


async def _nearest(
    sql: str,
    table: str,
    params: dict[str, Any],
    *,
    cids: Sequence[int] | None,
    count: int,
    multiplier: float | None,
    quantized: bool | None,
    seconds: float,
    ch: _Reads | None,
) -> list[dict[str, Any]]:
    """The rows of `sql`, a read of the `count` rows of `table` nearest to the vector
    `params` names, in the clusters `cids`, every one for None: codes first with a
    shortlist of `count` x `multiplier` where they apply (`vector_search_settings`),
    at full precision for `quantized` False. The read has `seconds`, in ClickHouse and
    in this process."""
    params = {**params, "c": count}
    if cids is not None:
        params["cids"] = [int(c) for c in cids]
    fragment = vector_search_settings(
        limit=count, table=table, fetch_multiplier=multiplier, quantized=quantized
    )
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            f"{sql} {fragment}".rstrip(), params=params
        )


async def scope_rows(
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    terms: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    ch: _Reads | None = None,
) -> int:
    """The value rows of the scope in `loom.memory_ivf` that every one of `terms` keeps,
    with the `params` they name: every value row with no term (`_fact_scope_rows`)."""
    bound = {**(params or {}), "org": org, "ns": namespace, "model": model, "scope": scope}
    return await index_store.count(_fact_scope_rows(terms), bound, ch)


async def chunk_rows(org: str, namespace: str, *, model: str, ch: _Reads | None = None) -> int:
    """The namespace's rows in `loom.memory_chunk_ivf` (`CHUNK_ROWS`)."""
    params = {"org": org, "ns": namespace, "model": model}
    return await index_store.count(CHUNK_ROWS, params, ch)


async def chunk_kept(
    org: str,
    namespace: str,
    *,
    model: str,
    terms: Sequence[str],
    params: Mapping[str, Any],
    ch: _Reads | None = None,
) -> int:
    """The namespace's chunk copy rows every one of a search's identity `terms` keeps."""
    sql = (
        f"SELECT count() AS n FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND "
        f"{' AND '.join(terms)} {_settings(index_store.COUNT_TIME)}"
    )
    return await index_store.count(sql, {**params, "org": org, "ns": namespace, "model": model}, ch)


# --- The build ---


def _ns(org: str, namespace: str, model: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "model": model}


async def batch_end(
    copy: Copy, org: str, namespace: str, *, model: str, after: str, rows: int
) -> tuple[str, bool]:
    """The cursor a back-fill batch of about `rows` base rows after `after` ends at, and
    whether it is the namespace's last: the base table's walk, as its index's build
    walks it."""
    return await copy.walk_end(org, namespace, model=model, after=after, rows=rows)


async def missing(
    copy: Copy, org: str, namespace: str, *, model: str, after: str, upto: str
) -> int:
    """The copy rows a range of the base table's servable heads lacks."""
    params = {**_ns(org, namespace, model), "after": copy.parse_cursor(after)}
    params["upto"] = copy.parse_cursor(upto)
    return await index_store.source_count(copy.missing, params, None)


async def fill(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    after: str,
    upto: str,
    rows: int,
    band: int,
) -> None:
    """Copy at most `rows` of those rows into the fresh tier under `band`, inside
    ClickHouse: no vector passes through the process."""
    params = {**_ns(org, namespace, model), "after": copy.parse_cursor(after), "rows": rows}
    params |= {"upto": copy.parse_cursor(upto), "band": band}
    await index_store.fill(copy.fill, params, None)


async def cluster_sizes(
    copy: Copy, org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[int, int]:
    """The copy rows of each cluster id, the fresh tier (0) among them."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            copy.cluster_sizes, params=_ns(org, namespace, model), settings=_BUILD_READ
        )
    return {int(r["cid"]): int(r["n"]) for r in rows}


async def sample_vectors(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    rows: int,
    of: int,
    seed: int,
    ch: CHClient | None = None,
) -> np.ndarray:
    """Up to `rows` of the namespace's `of` copy vectors of `dim` values, picked by their
    key's hash under `seed`, as float16 rows read off the RowBinary response: the process
    holds the sample, never a vector as Python floats."""
    params = {
        **_ns(org, namespace, model),
        "seed": seed,
        "of": max(of, rows, 1),
        "take": rows,
        "n": rows,
        "dim": dim,
    }
    vectors = np.empty((rows, dim), dtype=np.float16)
    n = 0
    layout = ch_stream.vector_layout(_SAMPLE_ROW, dim)
    with statement_timeout(FILL_SECONDS):
        async for got in ch_stream.fixed_rows(
            ch or get_client(), copy.sample, params, layout, settings=_BUILD_READ
        ):
            take = min(len(got), rows - n)
            vectors[n : n + take] = got["v"][:take]
            n += take
    return vectors[:n]


async def rewrite_rows(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    ids: tuple[int, int],
    band: int,
    rows: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The first `rows` copy rows, in cluster and key order, outside the id range `ids`
    (first, last) in `band`: the fresh tier, the ids of an earlier generation, and any
    row of another band."""
    params = {**_ns(org, namespace, model), "lo": ids[0], "hi": ids[1], "n": rows, "dim": dim}
    params["band"] = band
    with statement_timeout(FILL_SECONDS):
        return await (ch or _default_client()).query_all(
            copy.rewrite_rows, params=params, settings=_BUILD_READ
        )


async def held_in_range(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    ids: tuple[int, int],
    band: int,
    keys: Sequence[tuple[Any, ...]],
    ch: _CHClient | None = None,
) -> set[tuple[Any, ...]]:
    """Of `keys`, those that hold a row in the id range `ids` in `band` already: rows a
    stopped turn inserted there before it deleted their former rows."""
    if not keys:
        return set()
    params = {**_ns(org, namespace, model), "lo": ids[0], "hi": ids[1], "keys": list(keys)}
    params["band"] = band
    rows = await (ch or _default_client()).query_all(copy.held_in_range, params=params)
    return {copy.key_of(r) for r in rows}


def moved_row(copy: Copy, row: Mapping[str, Any], cid: int, band: int) -> dict[str, Any]:
    """A copy row inserted again under the cluster `cid` and `band`: every other column
    its own, and `part_key` the table's default."""
    out = {k: v for k, v in row.items() if k != "part_key"}
    out |= {"cid": cid, "band": band}
    if copy.scoped:
        out["scope"] = str(row["scope"])
        out["leg"] = str(row["leg"])
    return out


async def insert_moved(
    copy: Copy, rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Rows inserted again under their cluster, committed before it returns."""
    await copy_writes.insert_copy_rows(copy.table, rows, ch=ch)


async def delete_moved(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    moved: Sequence[tuple[int, int, tuple[Any, ...]]],
    ch: _CHClient | None = None,
) -> None:
    """Delete the former rows of rows moved into a cluster, by their former cluster, band
    and key (`moved`), applied before it returns: the next batch reads the rows left to
    move, and a row moved into the band under its own cluster stays."""
    if not moved:
        return
    params = {**_ns(org, namespace, model), "moved": [(c, b, *key) for c, b, key in moved]}
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(copy.delete_moved, params=params)


async def recall_sample(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    leg: str,
    vectors: int,
    seed: int,
    ch: _CHClient | None = None,
) -> list[tuple[tuple[Any, ...], list[float]]]:
    """Up to `vectors` stored vectors of the leg `leg` a recall check searches for, live
    rows picked by their key's hash under `seed`, each with its key."""
    params = {**_ns(org, namespace, model), "n": vectors, "seed": seed, "dim": dim}
    if copy.scoped:
        params["leg"] = leg
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            copy.recall_sample, params=params, settings={**_BUILD_READ, **SOURCE_SETTINGS}
        )
    return [(copy.key_of(r), [float(x) for x in r["v"]]) for r in rows]


async def exact_neighbours(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[Any, ...],
    vector: Sequence[float],
    count: int,
    ch: _CHClient | None = None,
) -> list[tuple[Any, ...]]:
    """The keys of the `count` copy rows nearest the stored vector `of` at full
    precision, one per memory key or chunk, its own left out: a recall check's
    reference. For `memory_ivf` the rows of its scope, both legs, as a search reads."""
    params: dict[str, Any] = {**_ns(org, namespace, model), "q": list(vector), "k": count}
    params["c"] = count * 4
    if copy.scoped:
        scope, agent, user_id, session_id, memory_key = of[:5]
        params.update(
            scope=scope,
            of_agent=agent,
            of_user=user_id,
            of_session=session_id,
            of_key=memory_key,
        )
    else:
        params.update(of_session=of[0], of_index=of[1], of_sha=of[2])
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            copy.exact_neighbours, params=params, settings=_BUILD_READ
        )
    return [copy.candidate_key(r) for r in rows]


async def counts(copy: Copy, org: str, namespace: str, *, model: str) -> dict[str, int]:
    """The namespace's copy rows of `model` (`n`) and its dead rows among them (`dead`):
    rows whose version is not the servable head of its key."""
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            copy.counts, params=_ns(org, namespace, model), settings=_BUILD_READ
        )
    row = rows[0] if rows else {}
    return {"n": int(row.get("n") or 0), "dead": int(row.get("dead") or 0)}


async def dead_keys(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    after: tuple[Any, ...] | None = None,
) -> list[tuple[Any, ...]]:
    """Up to `DEAD_BATCH_KEYS` keys of the scope's dead rows in key order, after the key
    `after` (from the first with None): for `memory_ivf` (agent, user, session, key,
    version) of the scope, for `memory_chunk_ivf` its chunk key."""
    params = {**_ns(org, namespace, model), "after": copy.first_dead if after is None else after}
    if copy.scoped:
        params["scope"] = scope
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            copy.dead_keys, params=params, settings=_BUILD_READ
        )
    return [copy.dead_key(r) for r in rows]


async def delete_dead(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    keys: Sequence[tuple[Any, ...]],
    wait: bool,
) -> None:
    """Delete the scope's dead rows by key: the writer's own housekeeping of versions its
    revisions replaced. With `wait` applied before it returns, else after it answers."""
    if not keys:
        return
    params = {**_ns(org, namespace, model), "dead": list(keys)}
    if copy.scoped:
        params["scope"] = scope
    sql = copy.delete_dead if wait else f"{copy.delete_dead} {_settings(_UNSYNCED)}"
    with statement_timeout(FILL_SECONDS):
        await _default_client().execute(sql, params=params)


async def delete_namespace(copy: Copy, org: str, namespace: str) -> None:
    """Delete every copy row of the namespace, of every model: a namespace whose scope no
    longer takes `ivf`."""
    with statement_timeout(FILL_SECONDS):
        await _default_client().execute(copy.delete_namespace, params={"org": org, "ns": namespace})


# Below every (org, namespace): no org is empty.
FIRST_NAMESPACE: Final = ("", "")


async def namespaces(copy: Copy, *, after: tuple[str, str]) -> list[tuple[str, str]]:
    """Every (org, namespace) after `after` that holds a row of the copy, in order: one
    read of the table's key prefix from there."""
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            f"SELECT org, namespace FROM {copy.table} "
            "WHERE (org, namespace) > ({org:String}, {ns:String}) "
            "GROUP BY org, namespace ORDER BY org, namespace",
            params={"org": after[0], "ns": after[1]},
            settings=_BUILD_READ,
        )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


# --- A derived shadow's clusters, trained within its label sets ---

# A shadow row's key as a recall check keeps it: its label set, then its key (`Copy.key`).
SetKey = tuple[int, str, str, str, str, str, int, str]
_SET_KEY_TYPE: Final = "Tuple(UInt64, String, String, String, String, String, UInt64, String)"

# The copy rows of each label set and cluster of a shadow, both legs of both scopes: what
# plans its clusters, and the fresh tier a read clamps its probes by.
SET_SIZES: Final = (
    f"SELECT set_id, cid, count() AS n FROM {COPY_TABLE} WHERE {_OF_COPY} GROUP BY set_id, cid"
)
# The rows each label set of a shadow's servable heads gives the copy, a value row and a
# key row of the value's width each: what a dry run plans its clusters over, before a
# fill.
SET_SOURCE_ROWS: Final = (
    "SELECT label_set_id AS set_id, count() + countIf("
    f"{_KEY_OF_WIDTH}) AS n FROM loom.memory_embeddings FINAL "
    f"WHERE {_OF_SOURCE} AND {_FACT_HEADS} GROUP BY set_id"
)
# A training sample of one label set's vectors, as `Copy.sample` picks a namespace's.
SAMPLE_SET: Final = (
    f"SELECT cid, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_OF_COPY} AND set_id = {{set:UInt64}} AND length(embedding) = {{dim:UInt32}} "
    f"AND {_FACT_HASH} % {{of:UInt64}} < {{take:UInt64}} LIMIT {{n:UInt32}}"
)
# The rows of one label set that no cluster of its run holds, in cluster and key order.
REWRITE_SET_ROWS: Final = (
    f"SELECT {_FACT_COLUMNS}, cid, CAST(embedding AS Array(Float32)) AS embedding "
    f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND set_id = {{set:UInt64}} "
    "AND NOT (cid BETWEEN {lo:UInt32} AND {hi:UInt32}) "
    f"AND length(embedding) = {{dim:UInt32}} ORDER BY cid, {_FACT_KEY} LIMIT {{n:UInt32}}"
)
# A recall check's sampled live rows of one label set, each with its key and vector.
SET_RECALL_SAMPLE: Final = (
    f"SELECT {_FACT_KEY_SELECT}, CAST(embedding AS Array(Float32)) AS v FROM {COPY_TABLE} "
    f"WHERE {_OF_COPY} AND set_id = {{set:UInt64}} AND length(embedding) = {{dim:UInt32}} "
    f"AND NOT {_FACT_DEAD} ORDER BY {_FACT_HASH} LIMIT {{n:UInt32}}"
)
# The vectors of the sampled keys a cut check kept, while each is live in its set.
SET_RECALL_VECTORS: Final = (
    f"SELECT set_id, {_FACT_KEY_SELECT}, CAST(embedding AS Array(Float32)) AS v "
    f"FROM {COPY_TABLE} WHERE {_OF_COPY} "
    f"AND (set_id, {_FACT_KEY}) IN {{keys:Array({_SET_KEY_TYPE})}} AND NOT {_FACT_DEAD}"
)


def _shadow_candidates(ranges: str) -> str:
    """The candidates of a shadow's rows of one scope nearest to the query within the key
    ranges `ranges`, one per memory key, as `_fact_candidates` reads a namespace's."""
    return (
        "SELECT agent, user_id, session_id, memory_key, min(distance) AS distance, "
        "count() AS n FROM (SELECT agent, user_id, session_id, memory_key, "
        "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
        f"FROM {COPY_TABLE} WHERE org = {{org:String}} AND embedding_model = {{model:String}} "
        f"AND scope = {{scope:String}} AND {ranges} ORDER BY distance ASC LIMIT {{c:UInt32}}) "
        "GROUP BY agent, user_id, session_id, memory_key "
        "ORDER BY distance ASC, agent, user_id, session_id, memory_key"
    )


def shadow_ranges_sql(
    pairs: Sequence[tuple[str, int]],
    clusters: Sequence[tuple[str, int, int]],
    params: dict[str, Any],
) -> str:
    """The term that keeps a read of shadows' copy rows to the (shadow, set id) key ranges
    `pairs` and the (shadow, set id, cluster) ranges `clusters` a query routes to within
    the clustered sets, bound in `params`; '' for none. A copy row carries no label
    column, so a shadow is never read whole: the ranges keep the read to the reader's
    label sets, and the fact statement's label condition on the base rows decides."""
    terms = []
    if pairs:
        held, bound = ch_params.one_of(
            "(namespace, set_id)", list(pairs), "shadow_sets", of="Tuple(String, UInt64)"
        )
        params.update(bound)
        terms.append(held)
    if clusters:
        routed, bound_ids = ch_params.one_of(
            "(namespace, set_id, cid)",
            [(ns, int(s), int(c)) for ns, s, c in clusters],
            "shadow_clusters",
            of="Tuple(String, UInt64, UInt32)",
        )
        params.update(bound_ids)
        terms.append(routed)
    return f"({' OR '.join(terms)})" if terms else ""


async def shadow_candidates(
    org: str,
    *,
    model: str,
    scope: str,
    vector: Sequence[float],
    pairs: Sequence[tuple[str, int]] = (),
    clusters: Sequence[tuple[str, int, int]] = (),
    count: int,
    multiplier: float | None,
    seconds: float,
    exact: bool = False,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """The keys of the `count` copy rows of shadows of `scope` nearest to `vector` within
    the key ranges (`shadow_ranges_sql`), one per key, nearest first, each with its
    distance and its rows among them (`n`): codes first with a shortlist of `count` x
    `multiplier`, or at full precision for `exact`, as `candidates` reads. None with no
    range."""
    params: dict[str, Any] = {"org": org, "model": model, "scope": scope, "q": list(vector)}
    ranges = shadow_ranges_sql(pairs, clusters, params)
    if not ranges:
        return []
    params["c"] = count
    fragment = vector_search_settings(
        limit=count,
        table=COPY_TABLE,
        fetch_multiplier=multiplier,
        quantized=False if exact else None,
    )
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            f"{_shadow_candidates(ranges)} {fragment}".rstrip(), params=params
        )


async def set_sizes(
    org: str, shadow: str, *, model: str, ch: _CHClient | None = None
) -> dict[int, dict[int, int]]:
    """The shadow's copy rows of `model` by label set, then by cluster (`SET_SIZES`)."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            SET_SIZES, params=_ns(org, shadow, model), settings=_BUILD_READ
        )
    out: dict[int, dict[int, int]] = {}
    for r in rows:
        out.setdefault(int(r["set_id"]), {})[int(r["cid"])] = int(r["n"])
    return out


async def set_source_rows(org: str, shadow: str, *, model: str) -> dict[int, int]:
    """The copy rows each label set of the shadow's servable heads of `model` gives
    (`SET_SOURCE_ROWS`)."""
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            SET_SOURCE_ROWS, params=_ns(org, shadow, model), settings=SOURCE_SETTINGS
        )
    return {int(r["set_id"]): int(r["n"]) for r in rows}


async def sample_set(
    org: str, shadow: str, *, model: str, dim: int, set_id: int, rows: int, of: int, seed: int
) -> np.ndarray:
    """Up to `rows` of the `of` vectors of one label set of the shadow, as
    `sample_vectors` picks a namespace's."""
    params = {
        **_ns(org, shadow, model),
        "set": set_id,
        "seed": seed,
        "of": max(of, rows, 1),
        "take": rows,
        "n": rows,
        "dim": dim,
    }
    vectors = np.empty((rows, dim), dtype=np.float16)
    n = 0
    layout = ch_stream.vector_layout(_SAMPLE_ROW, dim)
    with statement_timeout(FILL_SECONDS):
        async for got in ch_stream.fixed_rows(
            get_client(), SAMPLE_SET, params, layout, settings=_BUILD_READ
        ):
            take = min(len(got), rows - n)
            vectors[n : n + take] = got["v"][:take]
            n += take
    return vectors[:n]


async def rewrite_set_rows(
    org: str, shadow: str, *, model: str, dim: int, set_id: int, ids: tuple[int, int], rows: int
) -> list[dict[str, Any]]:
    """The first `rows` copy rows of one label set, in cluster and key order, whose
    cluster is outside its run `ids` (first, last): its fresh tier and the ids of an
    earlier generation."""
    params = {
        **_ns(org, shadow, model),
        "set": set_id,
        "lo": ids[0],
        "hi": ids[1],
        "n": rows,
        "dim": dim,
    }
    with statement_timeout(FILL_SECONDS):
        return await _default_client().query_all(
            REWRITE_SET_ROWS, params=params, settings=_BUILD_READ
        )


async def set_recall_sample(
    org: str, shadow: str, *, model: str, dim: int, set_id: int, vectors: int, seed: int
) -> list[tuple[SetKey, list[float]]]:
    """Up to `vectors` live rows of one label set a recall check searches for, picked by
    their key's hash under `seed`, each with its set and key."""
    params = {**_ns(org, shadow, model), "set": set_id, "n": vectors, "seed": seed, "dim": dim}
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            SET_RECALL_SAMPLE, params=params, settings={**_BUILD_READ, **SOURCE_SETTINGS}
        )
    return [((set_id, *FACTS.key_of(r)), [float(x) for x in r["v"]]) for r in rows]


async def set_recall_vectors(
    org: str, shadow: str, *, model: str, keys: Sequence[SetKey]
) -> dict[SetKey, list[float]]:
    """The vector of each of `keys` the shadow's copy still holds live in its set."""
    if not keys:
        return {}
    params = {**_ns(org, shadow, model), "keys": [tuple(k) for k in keys]}
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            SET_RECALL_VECTORS, params=params, settings={**_BUILD_READ, **SOURCE_SETTINGS}
        )
    return {(int(r["set_id"]), *FACTS.key_of(r)): [float(x) for x in r["v"]] for r in rows}

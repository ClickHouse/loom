"""The statements of memory's coded copies, `loom.memory_ivf` (memory versions, both
legs) and `loom.memory_chunk_ivf` (chunk rows): the rows a write copies, the back-fill
from the base table, a search's clustered candidate read, the reads and writes of the
`ivf` build (`server/memory/app/vector_ivf_build.py`), and the keyed deletes of the rows
it moves and of dead rows (`vector_copy` in the memory domain). The centroids are core's
(`server/core/vectors/index/vector_centroids.py`), and so are the statements on
`loom.memory_vector_state`.

A write files every copy row in the fresh tier (`cid` 0), which every read probes, and
the build moves it into its clusters (`rewrite_rows`, `moved`): no write assigns by a
generation a read may have stopped routing by. The candidate read names the namespace's
primary key prefix (`org`, `namespace`, `embedding_model`, then `scope` and `set_id`)
before the probed clusters, so ClickHouse reads only their granules.

A row a revision or a tombstone replaced stays in its cluster until the build deletes it
by key (`dead_keys`, `delete_dead`): the keyed read of the base table's live heads drops
what such a row proposes meanwhile. The dead keys are read in key order after the last
batch's, so no delete names a key twice whether or not the one before was applied yet.
A fill's delete is applied before it returns, so the training after it samples no dead
row; the audit's with `lightweight_deletes_sync = 0`. Every other delete here is
synchronous, so the next read of the build no longer finds the rows it named.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

import numpy as np

from server.core import ch_stream
from server.core.ch import CHClient, get_client, statement_timeout
from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.retention_stamps import STAMP_COLUMNS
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


class Copy(NamedTuple):
    """One copy's statements, which the build sends the same way for both."""

    table: str
    # A row's key as statements compare it, and as they return it (`key_of`).
    key: str
    key_select: str
    key_type: str
    # The candidate read of a search, before its `SETTINGS`, and the same read of every
    # cluster, a recall check's reference.
    candidates: str
    every_cluster: str
    # The back-fill: how many rows a range of the base table's heads lacks, and the
    # insert of at most `rows` of them, in the fresh tier.
    missing: str
    fill: str
    # The rows of no cluster of a generation's id range, in key order.
    rewrite_rows: str
    # Of a batch's keys, those that hold a row in the id range already.
    held_in_range: str
    # The delete of moved rows by key and former cluster.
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
    # The namespace's rows of every model, and their delete.
    held: str
    delete_namespace: str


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
_FACT_HEADS = f"{fact_index._SERVABLE} AND embedding_dim > 0 AND length(embedding) = embedding_dim"
_KEY_OF_WIDTH = (
    "memory_key_embedding_dim = embedding_dim AND length(memory_key_embedding) = embedding_dim"
)
_FACT_MISSING_ROWS = (
    "FROM loom.memory_embeddings FINAL ARRAY JOIN "
    f"arrayFilter(l -> l = 'value' OR ({_KEY_OF_WIDTH}), ['value', 'key']) AS leg_name "
    f"WHERE {_OF_SOURCE} AND {fact_index._RANGE} AND {_FACT_HEADS} "
    f"AND ({_VERSION}, leg_name) NOT IN ("
    f"SELECT {_FACT_KEY} FROM {COPY_TABLE} WHERE {_OF_COPY} AND {fact_index._RANGE})"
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


# A search's read of the probed clusters, and a recall check's reference read of every
# cluster.
FACT_CANDIDATES: Final = _fact_candidates(_PROBED)
# The value rows of one scope: the rows its clusters propose keys from, which a search
# weighs the share its narrowing terms keep against, as `vector_index.SCOPE_ROWS` does
# for a graph.
FACT_SCOPE_ROWS: Final = (
    f"SELECT count() AS n FROM {COPY_TABLE} WHERE {_OF_COPY} AND scope = {{scope:String}} "
    f"AND leg = 'value' {_settings(index_store.COUNT_TIME)}"
)
_FACT_LIVE = (
    f"SELECT {_VERSION} FROM loom.memory_embeddings FINAL "
    f"WHERE {_OF_SOURCE} AND {fact_index._SERVABLE}"
)
_FACT_DEAD = f"({_VERSION}) NOT IN ({_FACT_LIVE})"
# A dead row's key within its scope.
_FACT_DEAD_KEY = "agent, user_id, session_id, memory_key, version"
_FACT_HASH = f"cityHash64({_FACT_KEY}, {{seed:UInt64}})"

FACTS: Final = Copy(
    table=COPY_TABLE,
    key=_FACT_KEY,
    key_select=_FACT_KEY_SELECT,
    key_type=_FACT_KEY_TYPE,
    candidates=FACT_CANDIDATES,
    every_cluster=_fact_candidates(""),
    missing=f"SELECT count() AS n {_FACT_MISSING_ROWS}",
    fill=(
        f"INSERT INTO {COPY_TABLE} ({_FACT_PLAIN}, embedding, leg, set_id, cid) "
        f"SELECT {_FACT_PLAIN}, if(leg_name = 'key', memory_key_embedding, embedding) AS vector, "
        f"leg_name, 0, 0 {_FACT_MISSING_ROWS} LIMIT {{rows:UInt32}}"
    ),
    rewrite_rows=(
        f"SELECT {_FACT_COLUMNS}, cid, CAST(embedding AS Array(Float32)) AS embedding "
        f"FROM {COPY_TABLE} WHERE {_OF_COPY} AND NOT (cid BETWEEN {{lo:UInt32}} AND {{hi:UInt32}}) "
        f"AND length(embedding) = {{dim:UInt32}} ORDER BY cid, {_FACT_KEY} LIMIT {{n:UInt32}}"
    ),
    held_in_range=(
        f"SELECT {_FACT_KEY_SELECT} FROM {COPY_TABLE} WHERE {_OF_COPY} "
        "AND cid BETWEEN {lo:UInt32} AND {hi:UInt32} "
        f"AND ({_FACT_KEY}) IN {{keys:Array({_FACT_KEY_TYPE})}}"
    ),
    delete_moved=(
        f"DELETE FROM {COPY_TABLE} WHERE {_OF_COPY} AND (cid, {_FACT_KEY}) IN "
        "{moved:Array(Tuple(UInt32, String, String, String, String, String, UInt64, String))}"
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
    held=(
        f"SELECT count() AS n FROM {COPY_TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String}"
    ),
    delete_namespace=(
        f"DELETE FROM {COPY_TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    ),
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
    f"FROM loom.memory_chunks FINAL WHERE {_OF_SOURCE} AND {chunk_vector_index._RANGE} "
    f"AND {_CHUNK_HEADS} AND ({_ROW}) NOT IN ("
    f"SELECT {_ROW} FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND {chunk_vector_index._RANGE})"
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

CHUNKS: Final = Copy(
    table=CHUNK_COPY_TABLE,
    key=_CHUNK_KEY,
    key_select=_CHUNK_KEY_SELECT,
    key_type=_CHUNK_KEY_TYPE,
    candidates=CHUNK_CANDIDATES,
    every_cluster=_chunk_candidates(""),
    missing=f"SELECT count() AS n {_CHUNK_MISSING_ROWS}",
    fill=(
        f"INSERT INTO {CHUNK_COPY_TABLE} ({_CHUNK_PLAIN}, set_id, cid) "
        f"SELECT {_CHUNK_PLAIN}, 0, 0 {_CHUNK_MISSING_ROWS} LIMIT {{rows:UInt32}}"
    ),
    rewrite_rows=(
        f"SELECT {_CHUNK_COLUMNS}, cid, CAST(embedding AS Array(Float32)) AS embedding "
        f"FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} "
        "AND NOT (cid BETWEEN {lo:UInt32} AND {hi:UInt32}) "
        f"AND length(embedding) = {{dim:UInt32}} ORDER BY cid, {_CHUNK_KEY} LIMIT {{n:UInt32}}"
    ),
    held_in_range=(
        f"SELECT {_CHUNK_KEY_SELECT} FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} "
        "AND cid BETWEEN {lo:UInt32} AND {hi:UInt32} "
        f"AND ({_CHUNK_KEY}) IN {{keys:Array({_CHUNK_KEY_TYPE})}}"
    ),
    delete_moved=(
        f"DELETE FROM {CHUNK_COPY_TABLE} WHERE {_OF_COPY} AND (cid, {_CHUNK_KEY}) IN "
        "{moved:Array(Tuple(UInt32, String, UInt32, String, UInt32))}"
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
    held=(
        f"SELECT count() AS n FROM {CHUNK_COPY_TABLE} "
        "WHERE org = {org:String} AND namespace = {ns:String}"
    ),
    delete_namespace=(
        f"DELETE FROM {CHUNK_COPY_TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    ),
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
    rows of `scope`. None for `cids` reads every cluster (a recall check's reference).
    The read has `seconds`, in ClickHouse and in this process."""
    sql = copy.every_cluster if cids is None else copy.candidates
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "q": list(vector)}
    params["c"] = count
    if cids is not None:
        params["cids"] = [int(c) for c in cids]
    quantized = False if exact else None
    if copy is FACTS:
        params["scope"] = scope
        fragment = vector_search_settings(
            limit=count, table="loom.memory_ivf", fetch_multiplier=multiplier, quantized=quantized
        )
    else:
        fragment = vector_search_settings(
            limit=count,
            table="loom.memory_chunk_ivf",
            fetch_multiplier=multiplier,
            quantized=quantized,
        )
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            f"{sql} {fragment}".rstrip(), params=params
        )


async def scope_rows(
    org: str, namespace: str, *, model: str, scope: str, ch: _Reads | None = None
) -> int:
    """The value rows of the scope in `loom.memory_ivf` (`FACT_SCOPE_ROWS`)."""
    params = {"org": org, "ns": namespace, "model": model, "scope": scope}
    return await index_store.count(FACT_SCOPE_ROWS, params, ch)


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


def _cursor(copy: Copy, raw: str) -> tuple[Any, ...]:
    """A back-fill's cursor as the statements bind it; the start for ''."""
    if copy is FACTS:
        if not raw:
            return ("", "", "", "", "")
        scope, agent, user_id, session_id, memory_key = json.loads(raw)
        return str(scope), str(agent), str(user_id), str(session_id), str(memory_key)
    if not raw:
        return ("", 0, "")
    session_id, chunk_index, sha = json.loads(raw)
    return str(session_id), int(chunk_index), str(sha)


async def batch_end(
    copy: Copy, org: str, namespace: str, *, model: str, after: str, rows: int
) -> tuple[str, bool]:
    """The cursor a back-fill batch of about `rows` base rows after `after` ends at, and
    whether it is the namespace's last: the base table's walk, as its index's build
    walks it."""
    if copy is FACTS:
        return await fact_index.batch_end(org, namespace, model=model, after=after, rows=rows)
    return await chunk_vector_index.batch_end(org, namespace, model=model, after=after, rows=rows)


async def missing(
    copy: Copy, org: str, namespace: str, *, model: str, after: str, upto: str
) -> int:
    """The copy rows a range of the base table's servable heads lacks."""
    params = {**_ns(org, namespace, model), "after": _cursor(copy, after)}
    params["upto"] = _cursor(copy, upto)
    return await index_store.source_count(copy.missing, params, None)


async def fill(
    copy: Copy, org: str, namespace: str, *, model: str, after: str, upto: str, rows: int
) -> None:
    """Copy at most `rows` of those rows into the fresh tier, inside ClickHouse: no
    vector passes through the process."""
    params = {**_ns(org, namespace, model), "after": _cursor(copy, after), "rows": rows}
    params["upto"] = _cursor(copy, upto)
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
    rows: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The first `rows` copy rows, in cluster and key order, whose cluster is outside the
    id range `ids` (first, last): the fresh tier and the ids of an earlier generation."""
    params = {**_ns(org, namespace, model), "lo": ids[0], "hi": ids[1], "n": rows, "dim": dim}
    with statement_timeout(FILL_SECONDS):
        return await (ch or _default_client()).query_all(
            copy.rewrite_rows, params=params, settings=_BUILD_READ
        )


def key_of(copy: Copy, row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A copy row's key as `Copy.key` compares it."""
    if copy is FACTS:
        return (
            str(row.get("scope_name", row.get("scope"))),
            str(row["agent"]),
            str(row["user_id"]),
            str(row["session_id"]),
            str(row["memory_key"]),
            int(row["version"]),
            str(row.get("leg_name", row.get("leg"))),
        )
    sha = row.get("sha", row.get("content_sha256"))
    created = row.get("version", row.get("created_at"))
    version = int(created.timestamp()) if hasattr(created, "timestamp") else int(created)
    return (str(row["session_id"]), int(row["chunk_index"]), str(sha), version)


async def held_in_range(
    copy: Copy,
    org: str,
    namespace: str,
    *,
    model: str,
    ids: tuple[int, int],
    keys: Sequence[tuple[Any, ...]],
    ch: _CHClient | None = None,
) -> set[tuple[Any, ...]]:
    """Of `keys`, those that hold a row in the id range `ids` already: rows a stopped
    turn inserted there before it deleted their former rows."""
    if not keys:
        return set()
    params = {**_ns(org, namespace, model), "lo": ids[0], "hi": ids[1], "keys": list(keys)}
    rows = await (ch or _default_client()).query_all(copy.held_in_range, params=params)
    return {key_of(copy, r) for r in rows}


def moved_row(copy: Copy, row: Mapping[str, Any], cid: int) -> dict[str, Any]:
    """A copy row inserted again under the cluster `cid`: every other column its own."""
    out = {k: v for k, v in row.items() if k not in ("cid", "part_key")}
    out["cid"] = cid
    if copy is FACTS:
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
    moved: Sequence[tuple[int, tuple[Any, ...]]],
    ch: _CHClient | None = None,
) -> None:
    """Delete the former rows of rows moved into a cluster, by their former cluster and
    key, applied before it returns: the next batch reads the rows left to move."""
    if not moved:
        return
    params = {**_ns(org, namespace, model), "moved": [(cid, *key) for cid, key in moved]}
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
    if copy is FACTS:
        params["leg"] = leg
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            copy.recall_sample, params=params, settings={**_BUILD_READ, **SOURCE_SETTINGS}
        )
    return [(key_of(copy, r), [float(x) for x in r["v"]]) for r in rows]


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
    if copy is FACTS:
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
    return [candidate_key(copy, r) for r in rows]


def candidate_key(copy: Copy, row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What a candidate read proposes: a memory key (agent, user, session, key), or a
    chunk (session, index, hash)."""
    if copy is FACTS:
        return (
            str(row["agent"]),
            str(row["user_id"]),
            str(row["session_id"]),
            str(row["memory_key"]),
        )
    return (str(row["session_id"]), int(row["chunk_index"]), str(row["sha"]))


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
    if after is None:  # below every key: no memory key and no content hash is empty
        after = ("", "", "", "", 0) if copy is FACTS else ("", 0, "", 0)
    params = {**_ns(org, namespace, model), "after": after}
    if copy is FACTS:
        params["scope"] = scope
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            copy.dead_keys, params=params, settings=_BUILD_READ
        )
    if copy is FACTS:
        return [
            (
                str(r["agent"]),
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["memory_key"]),
                int(r["version"]),
            )
            for r in rows
        ]
    return [key_of(copy, r) for r in rows]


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
    if copy is FACTS:
        params["scope"] = scope
    sql = copy.delete_dead if wait else f"{copy.delete_dead} {_settings(_UNSYNCED)}"
    with statement_timeout(FILL_SECONDS):
        await _default_client().execute(sql, params=params)


async def holds(copy: Copy, org: str, namespace: str) -> bool:
    """Whether the copy holds a row of the namespace, of any model."""
    row = await _default_client().query_one(copy.held, {"org": org, "ns": namespace})
    return int((row or {}).get("n") or 0) > 0


async def delete_namespace(copy: Copy, org: str, namespace: str) -> None:
    """Delete every copy row of the namespace, of every model: a namespace whose scope no
    longer takes `ivf`."""
    with statement_timeout(FILL_SECONDS):
        await _default_client().execute(copy.delete_namespace, params={"org": org, "ns": namespace})


async def namespaces(copy: Copy) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the copy, in order: one read of the
    table's key prefix."""
    with statement_timeout(FILL_SECONDS):
        rows = await _default_client().query_all(
            f"SELECT org, namespace FROM {copy.table} GROUP BY org, namespace "
            "ORDER BY org, namespace",
            settings=_BUILD_READ,
        )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]

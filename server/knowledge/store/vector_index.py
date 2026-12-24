"""The chunk statements of a namespace's document vector index: the rows a write copies
into `loom.chunk_vectors`, and what the index build (`server/core/vectors/index/build.py`)
sends on `loom.chunks`, the index table and its staging table,
`loom.chunk_vectors_staging`. The module is the build's `IndexStore`. The statements on
`loom.chunk_vector_state` are core's (`server/core/vectors/index/state.py`).

Every insert into `loom.chunk_vectors` carries `materialize_skip_indexes_on_insert = 0`:
the part is written without its graph, so the statement costs what the chunk insert
beside it costs, and a merge builds the graph. A part without a graph is scanned. The
build fills the staging table the same way, and its merges build no graph either
(`exclude_materialize_skip_indexes_on_merge`): the build asks for the graphs once, with
`MATERIALIZE INDEX` on its own partition, so no build mutation runs on the table
searches read.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final, NamedTuple, Protocol

from server.core import pg
from server.core.ch import statement_timeout
from server.core.ch_class_settings import traffic_class_settings
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import pg_state
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_TIME_LIMIT_SECONDS,
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
)
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.domain.vector_index import DOCUMENT_INDEX, INDEX_COLUMNS
from server.knowledge.store.chunks import (
    MOVED_SQL,
    SERVED_SQL,
    RevisionMove,
    moves_params,
    moves_parts,
)
from server.knowledge.store.lexical import text_index_settings


class _SearchReader(Protocol):
    """What a search's candidate read needs of a client: a read sent with settings."""

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


# Every insert into the index table: the write waits for its rows, and the graph is
# left to a merge.
INDEX_INSERT_SETTINGS: dict[str, Any] = {
    "async_insert": 0,
    "wait_for_async_insert": 1,
    "materialize_skip_indexes_on_insert": 0,
}

_INDEX_COLUMNS = f"({', '.join(INDEX_COLUMNS)})"
# Rows of another model, or of another width than the index's, get no index row: a
# partition holds one model, and a part that holds a vector of another width cannot be
# merged into a part with a graph. A hidden chunk gets none either: the candidate read
# filters nothing after the graph, so it would take a slot a default search then drops.
_OF_MODEL = (
    "embedding_model = {model:String} AND embedding_dim = {dim:UInt16} "
    "AND length(embedding) = {dim:UInt16}"
)
_INDEXABLE = f"{_OF_MODEL} AND hidden = 0"


# The index rows of the chunks `chunks.copy_revision` copies, under the key the copy
# gives them. One row per key: a key is in a partition once. The copy gives every live
# ingestion of the revision the same version, so a chunk two of them hold (two writes
# of the source that raced, until the overtaken one is retired) is one key: its row is
# the newer ingestion's, the one that stays live where the chunks came from.
def _copy_revision(indexable: str) -> str:
    return (
        f"INSERT INTO loom.chunk_vectors {_INDEX_COLUMNS} "
        "SELECT org, {to_ns:String}, embedding_model, source_uri, chunk_idx, {to_v:UInt64}, "
        "agent, user_id, session_id, embedding FROM loom.chunks "
        "WHERE org = {org:String} AND source_uri = {uri:String} AND namespace = {ns:String} "
        f"AND {SERVED_SQL} AND {indexable} "
        "ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx"
    )


COPY_REVISION = _copy_revision(_INDEXABLE)
# A re-flagged copy (`chunks.copy_revision` with flags): the chunks its flags leave
# visible, whatever the copied rows held.
COPY_REVISION_SHOWN = _copy_revision(f"{_OF_MODEL} AND has({{shown:Array(UInt32)}}, chunk_idx)")

# The index rows of the chunks `chunks.copy_revisions` copies, as `COPY_REVISION` gives
# one document's: one row per (address, chunk), the newest ingestion's.
COPY_REVISIONS = (
    f"INSERT INTO loom.chunk_vectors {_INDEX_COLUMNS} "
    "SELECT org, namespace, embedding_model, source_uri, chunk_idx, "
    "{to_vs:Array(UInt64)}[indexOf({uris:Array(String)}, source_uri)], "
    "agent, user_id, session_id, embedding FROM loom.chunks "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    f"AND {MOVED_SQL} AND {_INDEXABLE} "
    "ORDER BY source_uri, chunk_idx, doc_version DESC LIMIT 1 BY source_uri, chunk_idx"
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

# --- The index build (`server/core/vectors/index/build.py`) ---
#
# It issues three kinds of statement on `loom.chunk_vectors`: the catch-up's `INSERT`,
# the `REPLACE PARTITION` that moves the staging table's parts in, and the erasure
# step's `DROP PARTITION ID`. On the staging table it adds `MATERIALIZE INDEX`. No row
# leaves either table one by one, and no statement asks for a merge.

_INDEX = DOCUMENT_INDEX.index_table
_STAGING = DOCUMENT_INDEX.staging_table
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
_KEY = "source_uri, chunk_idx, doc_version"
_LIVE = live_chunk_sql(namespace="ns", model="model")
_RANGE = "source_uri > {after:String} AND source_uri <= {upto:String}"
# Where a batch that starts after `after` ends: the address of the last of the next
# `n` chunk rows, and how many there were.
BATCH_END = (
    "SELECT max(source_uri) AS upto, count() AS n FROM (SELECT source_uri FROM loom.chunks "
    f"WHERE {_OF_INDEX} AND source_uri > {{after:String}} ORDER BY source_uri LIMIT {{n:UInt32}})"
)


def _missing_rows(table: str) -> str:
    """The live chunks of a range of addresses that hold no row in `table`: live chunks
    only, of the index's model and width only. One row per key: a key is in a partition
    once."""
    return (
        f"FROM loom.chunks WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND {_INDEXABLE} AND {_LIVE} AND {_RANGE} AND ({_KEY}) NOT IN (SELECT {_KEY} "
        f"FROM {table} WHERE {_OF_INDEX} AND {_RANGE}) LIMIT 1 BY {_KEY}"
    )


def _fill(table: str) -> str:
    """The fill: the rows of at most `rows` of those chunks, copied into `table` inside
    ClickHouse. The limit bounds one statement by rows, whatever a single address holds.
    Run again, it copies the next rows, and nothing once the range lacks none."""
    return (
        f"INSERT INTO {table} {_INDEX_COLUMNS} "
        f"SELECT {', '.join(INDEX_COLUMNS)} {_missing_rows(table)} LIMIT {{rows:UInt32}}"
    )


MISSING = f"SELECT count() AS n FROM (SELECT {_KEY} {_missing_rows(_INDEX)})"
FILL = _fill(_INDEX)
MISSING_STAGING = f"SELECT count() AS n FROM (SELECT {_KEY} {_missing_rows(_STAGING)})"
FILL_STAGING = _fill(_STAGING)
# How much sooner than FILL_TIME_LIMIT_SECONDS a fill statement is stopped. A drop waits
# that limit from the fill start, which is stamped before the statement begins, and a
# statement stopped at its own limit has ended, with no part left to commit, by then.
# not a setting: the wait before a drop is derived from the same limit.
FILL_COMMIT_MARGIN_SECONDS = 20
# The fill statement's limit, in ClickHouse and in this process: the client drops a
# statement at its class deadline unless a scope names another.
FILL_SECONDS = FILL_TIME_LIMIT_SECONDS - FILL_COMMIT_MARGIN_SECONDS
FILL_SETTINGS: dict[str, Any] = {**INDEX_INSERT_SETTINGS, "max_execution_time": FILL_SECONDS}


def _counts(span: str) -> str:
    """The index rows of a range of addresses, their distinct keys, and their dead
    rows: those whose chunk is no longer live (retired, deleted or moved out)."""
    return (
        f"SELECT count() AS n, uniqExact({_KEY}) AS keys, countIf(({_KEY}) NOT IN ("
        f"SELECT {_KEY} FROM loom.chunks WHERE {_OF_INDEX} AND {_LIVE} AND {span})) AS dead "
        f"FROM loom.chunk_vectors WHERE {_OF_INDEX} AND {span}"
    )


# A walk counts the index one batch of addresses at a time, so no statement reads the
# whole partition. A key names its address, so the ranges' sums are the index's.
COUNTS = _counts(_RANGE)
# Past the last address that holds a chunk the range has no end: the rows of documents
# whose chunks are gone lie there too.
COUNTS_TAIL = _counts("source_uri > {after:String}")
COUNTS_SETTINGS: dict[str, Any] = {"max_execution_time": FILL_TIME_LIMIT_SECONDS}


def _partition_ids(table: str) -> str:
    return (
        f"SELECT DISTINCT _partition_id AS partition_id FROM {table} "
        f"WHERE {_OF_INDEX} ORDER BY partition_id"
    )


PARTITION_IDS = _partition_ids(_INDEX)
PARTITION_IDS_STAGING = _partition_ids(_STAGING)
# The active parts of those partitions on the replica that answers. `estimate` is the
# rows a candidate read fetches at full precision: `graph_rows` at most from a part
# that holds a graph, and every row of a part that holds none, which is scanned.
# `part_rows` is each part's rows, which the graphs' loaded bytes are modelled from.
PARTS = (
    "SELECT count() AS parts, sum(rows) AS n, sum(if(secondary_indices_uncompressed_bytes > 0, "
    "least(rows, {graph_rows:UInt32}), rows)) AS estimate, groupArray(rows) AS part_rows, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)}"
)
# The active parts of each partition of the staging table, by partition, on the replica
# that answers, and how many of them hold their graph: the merge phase waits on the
# count, and the graphs are built once every part has its own.
STAGING_PARTS = (
    "SELECT partition_id, count() AS parts, sum(rows) AS n, "
    "countIf(secondary_indices_uncompressed_bytes > 0) AS graphs, groupArray(rows) AS part_rows "
    "FROM system.parts WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)} GROUP BY partition_id ORDER BY partition_id"
)
# The graphs of one partition of the staging table, built by a mutation ClickHouse runs
# in the background (`mutations_sync = 0`).
MATERIALIZE = (
    f"ALTER TABLE {_STAGING} MATERIALIZE INDEX embedding_hnsw IN PARTITION ID {{pid:String}}"
)
# The mutations that build the graphs of that partition since the build began: how
# many, whether every one is done, and the reason one last failed. The partition is
# named in the command, so two builds in flight never read each other's mutation.
MATERIALIZE_STATE = (
    "SELECT count() AS n, min(is_done) AS done, "
    "anyIf(latest_fail_reason, latest_fail_reason != '') AS failure FROM system.mutations "
    "WHERE database = currentDatabase() AND table = {table:String} "
    "AND position(command, 'MATERIALIZE INDEX embedding_hnsw') > 0 "
    "AND position(command, concat('PARTITION ID \\'', {pid:String}, '\\'')) > 0 "
    "AND create_time >= toDateTime(parseDateTime64BestEffortOrZero({since:String}, 3, 'UTC'))"
)
# The staging table's parts of one partition, graphs and all, in place of the index
# table's partition of the same id: one atomic swap that searches never see half done.
REPLACE = f"ALTER TABLE {_INDEX} REPLACE PARTITION ID {{pid:String}} FROM {_STAGING}"
# The namespaces that hold a row of the staging table, read from its partition metadata.
STAGED = f"SELECT org, namespace FROM {_STAGING} GROUP BY org, namespace ORDER BY org, namespace"
# The namespace's live visible chunk rows of the serving model: what an index of it
# would hold.
LIVE_CHUNKS = f"SELECT count() AS n FROM loom.chunks WHERE {_OF_INDEX} AND {_LIVE} AND hidden = 0"


def _sample(table: str) -> str:
    return f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX}"


# The key of one stored vector of the index or of its staging table, and of a spread of
# the staging table's, which the recall check scores the graphs on.
SAMPLE_ONE = f"{_sample(_INDEX)} LIMIT 1"
SAMPLE_ONE_STAGING = f"{_sample(_STAGING)} LIMIT 1"
SAMPLE_STAGING = f"{_sample(_STAGING)} ORDER BY cityHash64({_KEY}), {_KEY} LIMIT {{n:UInt32}}"
# How many of the keys a recall check kept the staging table holds, as the replica
# that answers reads it: a kept key names a stored vector only while its row is there.
HELD_KEYS_STAGING = (
    f"SELECT uniqExact({_KEY}) AS n FROM {_STAGING} WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array(Tuple(String, UInt32, UInt64))}}"
)
# The candidates of a vector search through the index. Its `WHERE` holds partition-key
# columns only, so ClickHouse filters nothing after the graph and cannot return a
# short page for a reason the caller cannot see. The distance is exact: the graph's
# candidates are rescored from the table's own full-precision column. A retired
# version is flagged, not filtered. The settings travel beside the text: ClickHouse
# 26.4 refuses a bound parameter in a `SETTINGS` clause.
_REFERENCE = "{q:Array(Float32)}"


def _candidates(table: str) -> str:
    return (
        "SELECT namespace, source_uri, chunk_idx, doc_version, "
        f"cosineDistance(embedding, {_REFERENCE}) AS distance, "
        "(org, namespace, embedding_model, source_uri, doc_version) IN ("
        "SELECT org, namespace, embedding_model, source_uri, doc_version "
        "FROM loom.chunk_supersessions "
        "WHERE org = {org:String} AND namespace IN {idx:Array(String)}) AS retired "
        f"FROM {table} WHERE org = {{org:String}} AND namespace IN {{idx:Array(String)}} "
        "AND embedding_model = {model:String} ORDER BY distance ASC LIMIT {c:UInt32}"
    )


CANDIDATES = _candidates(_INDEX)
# How many chunk rows of one namespace a search's filters keep, of the model, with a
# vector and not hidden, every version counted as the index keeps a retired one's row:
# over the rows the build counted, the share that decides whether its graph serves the
# filtered read. The filters follow `AND`; a count stopped at its time limit undercounts,
# which never sends a read to the graph that should scan.
FILTER_MATCHES = (
    "SELECT count() AS n FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    "AND embedding_model = {model:String} AND embedding_dim > 0 AND hidden = 0 AND "
)
# The time a filter count may take, in ClickHouse; past it the count stops where it is.
# not a setting: a planning budget, which a stopped count only makes more careful.
FILTER_MATCH_SECONDS: Final = 0.25
# The build's own reads search for a vector the index stores, named by its key. The
# statement takes the vector itself, as a scalar subquery ClickHouse evaluates before
# it reads the graph, so no vector passes through the process. The subquery is an
# aggregate, so it has a value on a table that holds no such row and ClickHouse can
# analyze the statement there: an empty vector. A key that left the index since it was
# sampled therefore fails the statement at the first row it compares: a stored vector
# and an empty one differ in size.
_OF_KEY = "({of_uri:String}, {of_idx:UInt32}, {of_v:UInt64})"


def _stored_vector(table: str) -> str:
    return (
        f"(SELECT any(CAST(embedding AS Array(Float32))) FROM {table} "
        f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
    )


def _candidates_of_stored(table: str) -> str:
    """The candidate statement on `table` with its stored vector as the reference."""
    return f"WITH {_stored_vector(table)} AS q {_candidates(table).replace(_REFERENCE, 'q')}"


CANDIDATES_OF_STORED = _candidates_of_stored(_INDEX)


# What a reader keeps of those candidates: the nearest `k` keys, each once and with its
# distance, without the retired versions and without the chunk the vector came from.
# The candidate statement is the subquery: ClickHouse reads the graph for the inner
# `LIMIT` and filters the rows it returned, so a retired row still takes one of the
# candidates. Chunks at one distance (one text under many addresses) order by key, as
# the exact scan orders them. That orders the candidates the graph returned: of more
# such chunks than candidates it returns some, and the scan names others, so the recall
# check compares the distances as well (`neighbours_found`). The recall check reads the
# staging table's graphs.
_CANDIDATES_STAGED = _candidates_of_stored(_STAGING)
NEAREST_KEYS_STAGING = (
    f"SELECT {_KEY}, distance FROM ({_CANDIDATES_STAGED}) WHERE NOT retired "
    f"AND ({_KEY}) != {_OF_KEY} "
    f"ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} LIMIT {{k:UInt32}}"
)
# The nearest live chunks of that vector by the exact scan of `loom.chunks`, without
# codes, each with its distance, the chunk the vector came from left out: what the
# recall check compares with. One row per key, its nearest: `loom.chunks` can hold a
# key in two live rows, and the index holds it once. Only the chunks the staging table
# holds a row of: rows written after the fill reach the index by the catch-up after
# the swap, and no graph of the staging table can return them.
EXACT_NEIGHBOURS_STAGING = (
    f"SELECT {_KEY}, cosineDistance(embedding, {_stored_vector(_STAGING)}) AS distance "
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
    f"AND {_INDEXABLE} AND {_LIVE} AND ({_KEY}) != {_OF_KEY} "
    f"AND ({_KEY}) IN (SELECT {_KEY} FROM {_STAGING} WHERE {_OF_INDEX}) "
    f"ORDER BY distance ASC, {_KEY} LIMIT 1 BY {_KEY} LIMIT {{k:UInt32}}"
)
# The candidate read of a stored vector of the staging table, counted on the replica
# that runs it: it loads the graphs of the namespace's staging parts there, which the
# build measures the cache's growth by.
LOAD_PROBE_STAGING = f"SELECT hostName() AS replica, count() AS n FROM ({_CANDIDATES_STAGED})"


class _BuildReads(NamedTuple):
    """The build's statements that read or fill one table: the index table, or its
    staging table."""

    missing: str
    fill: str
    partition_ids: str
    sample_one: str


# By whether the statement is the staging table's.
_BUILD_READS: Final = {
    False: _BuildReads(MISSING, FILL, PARTITION_IDS, SAMPLE_ONE),
    True: _BuildReads(MISSING_STAGING, FILL_STAGING, PARTITION_IDS_STAGING, SAMPLE_ONE_STAGING),
}
# The namespaces that hold a row of the index table, read from the table's partition
# metadata, and of those the ones that hold no `method` row.
INDEXED = "SELECT org, namespace FROM loom.chunk_vectors GROUP BY org, namespace"
ORPHANS = (
    f"SELECT org, namespace FROM ({INDEXED}) "
    "WHERE (org, namespace) NOT IN (SELECT org, namespace FROM loom.chunk_vector_state FINAL "
    f"WHERE slot = '{METHOD}') ORDER BY org, namespace"
)
_HEX = re.compile(r"[0-9a-f]+")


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
    shown: Sequence[int] | None = None,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of the chunks `chunks.copy_revision` copies into `to_namespace` at
    `to_version`, inside ClickHouse: no vector passes through the process. `shown`: the
    chunks a re-flagged copy leaves visible, in place of the copied rows' own flag."""
    flagged = {} if shown is None else {"shown": list(shown)}
    await (ch or _default_client()).execute(
        COPY_REVISION if shown is None else COPY_REVISION_SHOWN,
        params=flagged
        | {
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


async def copy_revisions_rows(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    *,
    model: str,
    dim: int,
    ch: _CHClient | None = None,
) -> None:
    """The index rows of the chunks `chunks.copy_revisions` copies, inside ClickHouse: one
    statement for every list of moves one set of parameters carries."""
    client = ch or _default_client()
    for part in moves_parts(moves):
        await client.execute(
            COPY_REVISIONS,
            params=moves_params(part) | {"org": org, "ns": namespace, "model": model, "dim": dim},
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


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The address a batch of about `rows` chunk rows after `after` ends at, and whether
    it is the namespace's last. ('', True) when no chunk follows `after`."""
    row = await (ch or _default_client()).query_one(
        BATCH_END, {"org": org, "ns": namespace, "model": model, "after": after, "n": rows}
    )
    n = int((row or {}).get("n") or 0)
    return (str(row["upto"]) if row and n else "", n < rows)


def _range_params(
    org: str, namespace: str, model: str, dim: int, after: str, upto: str
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "dim": dim,
        "after": after,
        "upto": upto,
    }


async def missing(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    staging: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """The live chunks of a range of addresses that hold no index row, or no row of the
    staging table with `staging`."""
    row = await (ch or _default_client()).query_one(
        _BUILD_READS[staging].missing, _range_params(org, namespace, model, dim, after, upto)
    )
    return int((row or {}).get("n") or 0)


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    rows: int,
    staging: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Copy the index rows of at most `rows` of those chunks into the index table, or
    the staging table with `staging`, inside ClickHouse: no vector passes through the
    process, and the part is written without its graph. The statement runs at the
    `background` traffic class's priority, below every read a request makes."""
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            _BUILD_READS[staging].fill,
            params={**_range_params(org, namespace, model, dim, after, upto), "rows": rows},
            settings={**traffic_class_settings("background"), **FILL_SETTINGS},
        )


async def counts(
    org: str,
    namespace: str,
    *,
    model: str,
    after: str,
    upto: str | None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The index rows of the addresses after `after` up to `upto`, or of every address
    after `after` for None: how many (`n`), their distinct keys (`keys`) and the dead
    rows among them (`dead`)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "after": after}
    with statement_timeout(FILL_TIME_LIMIT_SECONDS):
        rows = await (ch or _default_client()).query_all(
            COUNTS_TAIL if upto is None else COUNTS,
            params=params if upto is None else {**params, "upto": upto},
            settings=COUNTS_SETTINGS,
        )
    return {name: int(rows[0][name]) for name in COUNT_NAMES}


def _hex_ids(rows: list[dict[str, Any]], table: str) -> list[str]:
    """The partition ids a read returned, each checked to be hexadecimal before it names
    a partition."""
    ids = [str(row["partition_id"]) for row in rows]
    if not all(_HEX.fullmatch(i) for i in ids):
        raise ValueError(f"{table} returned a partition id that is not hexadecimal")
    return ids


async def partition_ids(
    org: str, namespace: str, *, model: str, staging: bool = False, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's partitions of `model` in the index table, or the
    staging table with `staging`, read under the namespace's own predicate."""
    rows = await (ch or _default_client()).query_all(
        _BUILD_READS[staging].partition_ids, params={"org": org, "ns": namespace, "model": model}
    )
    return _hex_ids(rows, _STAGING if staging else _INDEX)


async def staging_parts(
    org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The staging table's active parts of the namespace's partitions of `model` on the
    replica that answers: the partition ids (`ids`), how many parts (`parts`), how many
    of them hold their graph (`graphs`), their rows (`n`) and each part's rows
    (`part_rows`)."""
    ch = ch or _default_client()
    ids = await partition_ids(org, namespace, model=model, staging=True, ch=ch)
    out: dict[str, Any] = {"ids": ids, "parts": 0, "graphs": 0, "n": 0, "part_rows": []}
    if not ids:
        return out
    found = await ch.query_all(
        STAGING_PARTS, params={"table": DOCUMENT_INDEX.staging_name, "ids": ids}
    )
    for row in found:
        for name in ("parts", "graphs", "n"):
            out[name] += int(row[name] or 0)
        out["part_rows"] += [int(n) for n in row["part_rows"] or ()]
    return out


async def materialize(pid: str, *, ch: _CHClient | None = None) -> None:
    """Ask ClickHouse to build the graphs of the staging table's partition `pid`, a
    hexadecimal id the build read: the mutation runs in the background."""
    if not _HEX.fullmatch(pid):
        raise ValueError("a staging partition id that is not hexadecimal")
    await (ch or _default_client()).execute(
        MATERIALIZE, params={"pid": pid}, settings={"mutations_sync": 0}
    )


async def materialize_state(pid: str, *, since: str, ch: _CHClient | None = None) -> dict[str, Any]:
    """The mutations that build the graphs of the staging table's partition `pid`
    created at or after `since` (a build row's stamp): how many (`n`), whether every one
    is done (`done`), and the reason one last failed (`failure`, '' with none)."""
    row = await (ch or _default_client()).query_one(
        MATERIALIZE_STATE,
        {"table": DOCUMENT_INDEX.staging_name, "pid": pid, "since": since},
    )
    row = row or {}
    n = int(row.get("n") or 0)
    return {
        "n": n,
        "done": n > 0 and bool(row.get("done")),
        "failure": str(row.get("failure") or ""),
    }


async def replace(pid: str, *, ch: _CHClient | None = None) -> None:
    """Move the staging table's partition `pid` into the index table, in place of the
    index table's partition of that id. The statement has a fill statement's limit: the
    build stamps it as a fill, which an erasure's drop waits out."""
    if not _HEX.fullmatch(pid):
        raise ValueError("a staging partition id that is not hexadecimal")
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            REPLACE, params={"pid": pid}, settings={"max_execution_time": FILL_SECONDS}
        )


async def staged(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the staging table."""
    rows = await (ch or _default_client()).query_all(STAGED)
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def parts(
    org: str, namespace: str, *, model: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The index's active parts on the replica that answers: how many (`parts`), their
    rows (`n`), the rescoring estimate (`estimate`), their bytes on disk (`disk_bytes`)
    and each part's rows (`part_rows`). The partition ids are read under the
    namespace's own predicate and checked to be hexadecimal before they name a
    partition."""
    ch = ch or _default_client()
    ids = await partition_ids(org, namespace, model=model, ch=ch)
    names = ("parts", "n", "estimate", "disk_bytes")
    if not ids:
        return {**dict.fromkeys(names, 0), "part_rows": []}
    row = await ch.query_one(
        PARTS,
        {"table": DOCUMENT_INDEX.index_name, "ids": ids, "graph_rows": RESCORED_ROWS_PER_GRAPH},
    )
    if row is None:
        raise ValueError("system.parts returned no row for loom.chunk_vectors")
    return {
        **{name: int(row[name] or 0) for name in names},
        "part_rows": [int(n) for n in row["part_rows"] or ()],
    }


async def live_chunks(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> int:
    """The namespace's live chunk rows of `model`."""
    row = await (ch or _default_client()).query_one(
        LIVE_CHUNKS, {"org": org, "ns": namespace, "model": model}
    )
    return int((row or {}).get("n") or 0)


async def stored_key(
    org: str, namespace: str, *, model: str, staging: bool = False, ch: _CHClient | None = None
) -> tuple[str, int, int] | None:
    """The key of one stored vector of the index, or of the staging table with
    `staging`; None when it holds none."""
    row = await (ch or _default_client()).query_one(
        _BUILD_READS[staging].sample_one, {"org": org, "ns": namespace, "model": model}
    )
    return _key(row) if row else None


async def sample(
    org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
) -> list[tuple[str, int, int]]:
    """The keys of up to `vectors` stored vectors of the staging table, spread by the
    hash of the key."""
    rows = await (ch or _default_client()).query_all(
        SAMPLE_STAGING, params={"org": org, "ns": namespace, "model": model, "n": vectors}
    )
    return [_key(r) for r in rows]


async def held_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    keys: Sequence[tuple[str, int, int]],
    ch: _CHClient | None = None,
) -> int:
    """How many of `keys` the staging table holds."""
    row = await (ch or _default_client()).query_one(
        HELD_KEYS_STAGING, {"org": org, "ns": namespace, "model": model, "keys": list(keys)}
    )
    return int((row or {}).get("n") or 0)


def _key(row: dict[str, Any]) -> tuple[str, int, int]:
    return str(row["source_uri"]), int(row["chunk_idx"]), int(row["doc_version"])


def _distances(rows: list[dict[str, Any]]) -> dict[tuple[str, int, int], float]:
    """Each row's key with its distance, in the rows' order. The statement returns a
    key once."""
    return {_key(r): float(r["distance"]) for r in rows}


def _search_settings(count: int, candidate_list: int, seconds: int) -> dict[str, Any]:
    """What a read through the index's graph of `count` candidates, its `LIMIT`, is sent
    with. ClickHouse reads no graph for a `LIMIT` above
    `max_limit_for_vector_search_queries` and scans instead, without saying so: each
    read allows its own."""
    return {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": candidate_list,
        "max_limit_for_vector_search_queries": count,
        "max_execution_time": seconds,
    }


def _stored_params(
    org: str, namespace: str, model: str, of: tuple[str, int, int], count: int
) -> dict[str, Any]:
    """The parameters of a candidate read whose reference is the stored vector `of`."""
    return {
        "org": org,
        "ns": namespace,
        "idx": [namespace],
        "model": model,
        "of_uri": of[0],
        "of_idx": of[1],
        "of_v": of[2],
        "c": count,
    }


async def candidates(
    org: str,
    namespaces: Sequence[str],
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _SearchReader | None = None,
) -> list[dict[str, Any]]:
    """The `count` index rows of the namespaces nearest to `vector`, nearest first, each
    with its exact distance and whether its version is retired: a search's read
    through the index. The read has `seconds`, in ClickHouse and in this process."""
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            CANDIDATES,
            params={
                "org": org,
                "idx": list(namespaces),
                "model": model,
                "q": list(vector),
                "c": count,
            },
            settings=_search_settings(count, candidate_list, seconds),
        )


async def filter_matches(
    org: str,
    namespace: str,
    *,
    model: str,
    filters: Sequence[str],
    params: dict[str, Any],
    ch: _SearchReader | None = None,
) -> int:
    """How many chunk rows of the namespace the request's `filters` keep, with their
    `params`, as far as the count got in `FILTER_MATCH_SECONDS`."""
    stop = {"max_execution_time": FILTER_MATCH_SECONDS, "timeout_overflow_mode": "break"}
    with statement_timeout(1):
        rows = await (ch or _default_client()).query_all(
            FILTER_MATCHES + " AND ".join(filters),
            params={**params, "org": org, "ns": namespace, "model": model},
            settings=stop | text_index_settings(list(filters)).get("settings", {}),
        )
    return int(rows[0]["n"]) if rows else 0


async def candidates_of_stored(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `count` index rows of the namespace nearest to the stored vector of the key
    `of`, nearest first, each with its exact distance and whether its version is
    retired. The read has `seconds`, in ClickHouse and in this process."""
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            CANDIDATES_OF_STORED,
            params=_stored_params(org, namespace, model, of, count),
            settings=_search_settings(count, candidate_list, seconds),
        )


async def load_probe(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> str:
    """Load the graphs of the namespace's staging parts with the candidate read of the
    stored vector of the key `of`; the replica that ran it. The read has `seconds`."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            LOAD_PROBE_STAGING,
            params=_stored_params(org, namespace, model, of, count),
            settings=_search_settings(count, candidate_list, seconds),
        )
    return str(rows[0]["replica"]) if rows else ""


async def nearest_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    of: tuple[str, int, int],
    count: int,
    candidate_list: int,
    seconds: int,
    keys: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int, int], float]:
    """The nearest `keys` keys among the `count` candidates of the stored vector of the
    key `of` in the namespace's staging table, each once with its distance and nearest
    first, without the retired versions and without the chunk `of`."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            NEAREST_KEYS_STAGING,
            params={**_stored_params(org, namespace, model, of, count), "k": keys},
            settings=_search_settings(count, candidate_list, seconds),
        )
    return _distances(rows)


async def exact_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    of: tuple[str, int, int],
    count: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int, int], float]:
    """The keys of the `count` live chunks the staging table holds nearest to its stored
    vector of the key `of`, by the exact scan, each with its distance and nearest
    first, without the chunk `of`."""
    rows = await (ch or _default_client()).query_all(
        EXACT_NEIGHBOURS_STAGING,
        params={
            "org": org,
            "ns": namespace,
            "model": model,
            "dim": dim,
            "of_uri": of[0],
            "of_idx": of[1],
            "of_v": of[2],
            "k": count,
        },
    )
    return _distances(rows)


async def orphans(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the index table and no `method` row.
    Under the Postgres authority the partitions are read first, then the method rows:
    a method written before the second read keeps its namespace's partitions, as one
    written before the joined statement does. A name Postgres cannot store holds no
    method row there."""
    client = ch or _default_client()
    if not pg.enabled():
        rows = await client.query_all(ORPHANS)
        return [(str(r["org"]), str(r["namespace"])) for r in rows]
    indexed = await client.query_all(INDEXED)
    methods, _now_ms = await pg_state.read_slots((METHOD,))
    held = {(r["org"], r["namespace"]) for r in methods}
    return sorted(key for r in indexed if (key := (str(r["org"]), str(r["namespace"]))) not in held)

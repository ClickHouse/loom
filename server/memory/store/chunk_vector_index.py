"""The statements of a namespace's memory chunk index: the rows a write copies into
`loom.memory_chunk_vectors`, what the index build (`server/core/vectors/index/build.py`)
sends on `loom.memory_chunks`, the index table and its staging table,
`loom.memory_chunk_vectors_staging`, and a search's reads of the graph. The module is the
build's `IndexStore` for the chunk plane, as `server/memory/store/vector_index.py` is for
memories. The statements on `loom.memory_vector_state` are core's
(`server/core/vectors/index/state.py`), and so are the ones on the staging table that
every plane shares (`server/core/vectors/index/staging.py`).

An index row's key is its chunk's sort key and its `created_at`, the version of a
`loom.memory_chunks` row (`chunk_vector_index.Key`). `loom.memory_chunks` keeps no
retention window, so no statement here takes an expiry: the plane's `expiry_days` hook
answers 0 for every namespace.

Every insert into `loom.memory_chunk_vectors` carries `materialize_skip_indexes_on_insert
= 0`, as the memory index's do: a merge builds the graph. A write sends its index rows
before its chunks, in blocks of at most 100 index partitions.

The source is read `FINAL` under the shared `SOURCE_SETTINGS`, so the tombstone
term stays after the versions collapse.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.vectors.index import staging
from server.core.vectors.index import state as index_state
from server.core.vectors.index import warm as warm_replicas
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.domain import (
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
    count_columns,
)
from server.memory.domain.chunk_vector_index import COPIED_COLUMNS, Key, index_rows, partition
from server.memory.domain.vector_copy import CHUNK_COPY_TABLE, chunk_copy_rows
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX
from server.memory.store import copy_writes, index_store

_INDEX = MEMORY_CHUNK_INDEX.index_table
_STAGING = MEMORY_CHUNK_INDEX.staging_table
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
# A row's version as both tables hold it, in their own types: what a statement compares
# across them.
_ROW = "session_id, chunk_index, content_sha256, created_at"
# A row's key as a statement returns it (`Key`): the hash as text, the version as its Unix
# time, under names no column has.
_KEY = "session_id, chunk_index, toString(content_sha256), toUInt32(created_at)"
_KEY_SELECT = (
    "session_id, chunk_index, toString(content_sha256) AS sha, toUInt32(created_at) AS version"
)
_NAMED_KEY = "session_id, chunk_index, sha, version"
_KEY_TYPE = "Tuple(String, UInt32, String, UInt32)"
# A walk's cursor: the source's sort key after the namespace.
_CURSOR = "(session_id, chunk_index, toString(content_sha256))"
_CURSOR_TYPE = "Tuple(String, UInt32, String)"
_AFTER = f"{_CURSOR} > {{after:{_CURSOR_TYPE}}}"
# A batch's range of the walk, which the chunk copy's back-fill walks too (`vector_copy`).
RANGE = f"{_AFTER} AND {_CURSOR} <= {{upto:{_CURSOR_TYPE}}}"
# A chunk row the index serves: no tombstone, of the build's model; and one it takes a row
# of, whose vector has the build's width too, by the array's size subcolumn: under FINAL,
# ClickHouse 26.11 and older read every vector for `length()`.
_SERVABLE = "tombstoned_at IS NULL AND embedding_model = {model:String}"
_INDEXABLE = f"{_SERVABLE} AND embedding_dim = {{dim:UInt16}} AND embedding.size0 = {{dim:UInt16}}"
_OF_SOURCE = "org = {org:String} AND namespace = {ns:String}"
_SOURCE = f"loom.memory_chunks FINAL WHERE {_OF_SOURCE}"

# Where a batch that starts after `after` ends: the cursor of the last of the next `n`
# chunk rows of the model, and how many there were.
BATCH_END = (
    f"SELECT max(c) AS upto, count() AS n FROM (SELECT {_CURSOR} AS c "
    f"FROM loom.memory_chunks WHERE {_OF_INDEX} AND c > {{after:{_CURSOR_TYPE}}} "
    "ORDER BY c LIMIT {n:UInt32})"
)


def _missing_rows(table: str) -> str:
    """The rows of a range's servable chunks that `table` lacks: one read of the source
    under FINAL, one row per chunk, and one set of the rows `table` holds."""
    return (
        f"FROM {_SOURCE} AND {RANGE} AND {_INDEXABLE} "
        f"AND ({_ROW}) NOT IN (SELECT {_ROW} FROM {table} WHERE {_OF_INDEX} AND {RANGE})"
    )


_COLUMNS = ", ".join(COPIED_COLUMNS)


def _fill(table: str) -> str:
    """The rows of at most `rows` of those chunks, copied inside ClickHouse."""
    return (
        f"INSERT INTO {table} ({_COLUMNS}) SELECT {_COLUMNS} {_missing_rows(table)} "
        "LIMIT {rows:UInt32}"
    )


MISSING = f"SELECT count() AS n {_missing_rows(_INDEX)}"
FILL = _fill(_INDEX)
MISSING_STAGING = f"SELECT count() AS n {_missing_rows(_STAGING)}"
FILL_STAGING = _fill(_STAGING)


def _counts(span: str) -> str:
    """The index rows of a range, their distinct keys, and their dead rows: those whose
    version is not a servable chunk row's (`COUNT_NAMES`)."""
    dead = f"({_ROW}) NOT IN (SELECT {_ROW} FROM {_SOURCE} AND {span} AND {_SERVABLE})"
    return (
        f"SELECT count() AS n, uniqExact({_ROW}) AS keys, {count_columns(dead, False)} "
        f"FROM {_INDEX} WHERE {_OF_INDEX} AND {span}"
    )


# A walk's count of one batch of the cursor, and of every cursor past the last.
COUNTS, COUNTS_TAIL = _counts(RANGE), _counts(_AFTER)


def _partition_ids(table: str) -> str:
    return (
        f"SELECT DISTINCT _partition_id AS partition_id FROM {table} "
        f"WHERE {_OF_INDEX} ORDER BY partition_id"
    )


PARTITION_IDS = _partition_ids(_INDEX)
PARTITION_IDS_STAGING = _partition_ids(_STAGING)
# The active parts of those partitions on the replica that answers, as
# `server/knowledge/store/vector_index.py` reads them for the document index.
PARTS = (
    "SELECT count() AS parts, sum(rows) AS n, sum(if(secondary_indices_uncompressed_bytes > 0, "
    "least(rows, {graph_rows:UInt32}), rows)) AS estimate, groupArray(rows) AS part_rows, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)}"
)


def _sample(table: str) -> str:
    return f"SELECT {_KEY_SELECT} FROM {table} WHERE {_OF_INDEX}"


# The key of one stored vector of the index or of its staging table; a spread of the
# staging table's keys, each once, which the recall check scores the graph on; and how
# many of the keys a check kept the staging table holds.
SAMPLE_ONE = f"{_sample(_INDEX)} LIMIT 1"
SAMPLE_ONE_STAGING = f"{_sample(_STAGING)} LIMIT 1"
SAMPLE_STAGING = (
    f"{_sample(_STAGING)} ORDER BY cityHash64({_KEY}), {_NAMED_KEY} "
    f"LIMIT 1 BY {_NAMED_KEY} LIMIT {{n:UInt32}}"
)
HELD_KEYS_STAGING = (
    f"SELECT uniqExact({_KEY}) AS n FROM {_STAGING} WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array({_KEY_TYPE})}}"
)
# The build's own reads search for a vector the index stores, named by its key: the
# vector is a scalar subquery, so none passes through the process.
_OF_KEY = "({of_session:String}, {of_index:UInt32}, {of_sha:String}, {of_v:UInt32})"
_OF_CHUNK = "({of_session:String}, {of_index:UInt32}, {of_sha:String})"


def _stored_vector(table: str) -> str:
    return (
        f"(SELECT any(CAST(embedding AS Array(Float32))) FROM {table} "
        f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
    )


def _every_partition(table: str) -> str:
    """The candidate read of a stored vector through the namespace's graph in `table`.
    The `WHERE` holds partition-key columns only, so ClickHouse filters nothing after the
    graph."""
    return (
        f"WITH {_stored_vector(table)} AS q SELECT {_KEY_SELECT}, "
        f"cosineDistance(embedding, q) AS distance "
        f"FROM {table} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}"
    )


# What the recall check keeps of the candidates of a stored vector of the staging table:
# the nearest `k` keys, without the rows of the chunk the vector came from. A dead row
# takes one of the spare keys.
NEAREST_KEYS_STAGING = (
    f"SELECT {_NAMED_KEY}, distance FROM ({_every_partition(_STAGING)}) "
    f"WHERE (session_id, chunk_index, sha) != {_OF_CHUNK} "
    f"ORDER BY distance ASC, {_NAMED_KEY} LIMIT 1 BY {_NAMED_KEY} LIMIT {{k:UInt32}}"
)
# The nearest servable chunk rows of that vector by the exact scan of the source, the
# vector's own chunk left out: what the recall check compares with. Only the rows the
# staging table holds a row of.
EXACT_NEIGHBOURS_STAGING = (
    f"SELECT {_KEY_SELECT}, cosineDistance(embedding, {_stored_vector(_STAGING)}) AS distance "
    f"FROM {_SOURCE} AND {_INDEXABLE} "
    f"AND (session_id, chunk_index, toString(content_sha256)) != {_OF_CHUNK} "
    f"AND ({_ROW}) IN (SELECT {_ROW} FROM {_STAGING} WHERE {_OF_INDEX}) "
    f"ORDER BY distance ASC, {_NAMED_KEY} LIMIT {{k:UInt32}}"
)
# That read of the staging table, counted on the replica that runs it: the build
# measures the cache's growth by it.
LOAD_PROBE_STAGING = (
    f"SELECT hostName() AS replica, count() AS n FROM ({_every_partition(_STAGING)})"
)
# What each replica runs of the build's warm-up read (`warm`): that read of the index
# table.
WARM_EACH = warm_replicas.each_warmed(_every_partition(_INDEX))

# The candidates of a memory search's chunk leg through the namespace's graph: the rows
# nearest to the query, one per chunk row key (session_id, chunk_index, content_sha256),
# with the nearer of its rows' distances and how many rows the graph gave of it. A key is
# one text, so its rows hold one vector whatever their version or writer, and a
# distance stays with the text it was measured on: a revised chunk's dead row proposes
# its old key, which no live chunk row holds. The graph's own `WHERE` holds
# partition-key columns only, so ClickHouse filters nothing after the graph. The
# distance is exact: the graph's candidates are rescored from the table's own
# full-precision column. The keyed reads of `loom.memory_chunks` that rank the
# candidates decide which are live.
CANDIDATES = (
    "SELECT session_id, chunk_index, toString(content_sha256) AS sha, "
    "min(distance) AS distance, count() AS n "
    "FROM (SELECT session_id, chunk_index, content_sha256, "
    "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
    f"FROM {_INDEX} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}) "
    "GROUP BY session_id, chunk_index, content_sha256 "
    "ORDER BY distance ASC, session_id, chunk_index, sha"
)

# The time limit of a search's counts (`index_rows_count`, `kept_count`).
_COUNT_SETTINGS = index_store.settings_clause(index_store.COUNT_TIME)
# The rows of the namespace's partition, dead ones included until the audit: the rows its
# graph proposes chunks from, which a search weighs the share its identity bounds keep
# against.
INDEX_ROWS = f"SELECT count() AS n FROM {_INDEX} WHERE {_OF_INDEX} {_COUNT_SETTINGS}"
# The chunk rows a namespace's graph of a model and width holds once built. A dry run of
# `hnsw` prices the memory graphs by them and the memory index's (`vector_index_build`).
GRAPH_ROWS = f"SELECT count() AS n FROM {_SOURCE} AND {_INDEXABLE}"

# The build's statements that read or fill one table, the index table or its staging
# table, by table.
_BUILD_READS: Final = {
    _INDEX: staging.BuildReads(_INDEX, MISSING, FILL, PARTITION_IDS, SAMPLE_ONE),
    _STAGING: staging.BuildReads(
        _STAGING, MISSING_STAGING, FILL_STAGING, PARTITION_IDS_STAGING, SAMPLE_ONE_STAGING
    ),
}


def _reads(table: str) -> staging.BuildReads:
    """The build's statements on `table`; raises ValueError for a table the store has
    none of, before any statement names it."""
    reads = _BUILD_READS.get(table)
    if reads is None:
        raise ValueError(f"no build statements on {table}")
    return reads


# Every namespace that holds a row of the index table, each with whether a `method` row
# it reads names it: the namespace's or a memory scope's, which the chunk index follows
# (`MEMORY_CHUNK_INDEX.follows`).
INDEXED_NAMED = (
    "SELECT org, namespace, (org, namespace) IN (SELECT org, namespace FROM "
    "loom.memory_vector_state FINAL "
    f"WHERE {index_state.slot_is(index_state.unit_slots(MEMORY_CHUNK_INDEX, METHOD))}) AS named "
    f"FROM (SELECT org, namespace FROM {_INDEX} GROUP BY org, namespace) "
    "ORDER BY org, namespace"
)


# --- The writes ---


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Index rows, in blocks of at most 100 index partitions."""
    await index_store.insert(_INDEX, rows, partition, ch)


class Targets(NamedTuple):
    """Where a batch's index rows go: the model and width each namespace of an org takes
    index rows of, by org, and the (org, namespace) pairs whose `chunks` scope takes
    `ivf`, whose rows the coded copy `loom.memory_chunk_ivf` holds, each with the band
    they take there (`copy_bands`)."""

    orgs: dict[str, dict[str, tuple[str, int]]]
    copy_bands: Mapping[tuple[str, str], int] = MappingProxyType({})


async def read_targets(rows: Sequence[Mapping[str, Any]]) -> Targets:
    """The index and copy targets of the orgs of a batch of `loom.memory_chunks` rows,
    from each org's cached state of the chunk index (`index_state.index_targets`) and of
    the memory index (`copy_writes.ivf_bands`: the chunk copy follows the memory scopes'
    methods, `IndexSpec.follows`), every read concurrent. An org whose state cannot be read
    takes none: the build's walk, and the `ivf` build's audit, copy its rows. With the
    index turned off for the deployment the copies' targets alone are read."""
    orgs = sorted({str(r["org"]) for r in rows})
    copy_bands, targets = await asyncio.gather(
        copy_writes.ivf_bands(rows, MEMORY_CHUNK_INDEX, band_slot=copy_writes.CHUNK_BAND_SLOT),
        _index_targets(orgs),
    )
    return Targets(targets, copy_bands)


async def _index_targets(orgs: Sequence[str]) -> dict[str, dict[str, tuple[str, int]]]:
    """The chunk index's targets of each of `orgs` that takes rows; none, and no read,
    with the index turned off for the deployment."""
    if switched_off():
        return {}
    found = await asyncio.gather(
        *(index_state.index_targets(MEMORY_CHUNK_INDEX, org) for org in orgs)
    )
    # One build unit a namespace, of scope '', which no namespace-wide build precedes.
    return {
        org: {ns: target for (ns, _), target in of_org.own.items()}
        for org, of_org in zip(orgs, found, strict=True)
        if of_org is not None
    }


async def write_index_rows(
    rows: Sequence[Mapping[str, Any]], targets: Targets, *, ch: _CHClient | None = None
) -> None:
    """The copy and index rows of a batch of `loom.memory_chunks` rows, sent before the
    batch itself: one for every row with no tombstone, of a namespace `targets` names,
    whose vector is of the model and width it names (`chunk_vector_index.index_rows`),
    and one in the fresh tier of its copy, under the namespace's band, for every such row
    with a vector of a namespace whose `chunks` scope is `ivf`
    (`vector_copy.chunk_copy_rows`)."""
    if targets.copy_bands:
        copies = chunk_copy_rows(rows, bands=targets.copy_bands)
        await copy_writes.insert_copy_rows(CHUNK_COPY_TABLE, copies, ch=ch)
    out: list[dict[str, Any]] = []
    for org, of_org in targets.orgs.items():
        out += index_rows((r for r in rows if r["org"] == org), targets=of_org)
    if out:
        await insert_index_rows(out, ch=ch)


# --- The index build ---


def parse_cursor(raw: str) -> tuple[str, int, str]:
    """A walk's cursor as the statements bind it; the start for ''."""
    if not raw:
        return ("", 0, "")
    session_id, chunk_index, content_sha256 = json.loads(raw)
    return str(session_id), int(chunk_index), str(content_sha256)


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The cursor a batch of about `rows` chunk rows after `after` ends at, and whether
    it is the namespace's last. ('', True) when no row follows `after`."""
    params = {"org": org, "ns": namespace, "model": model, "after": parse_cursor(after)}
    return await index_store.batch_end(BATCH_END, params, rows, ch)


def _range_params(
    org: str, namespace: str, model: str, dim: int, after: str, upto: str
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "dim": dim,
        "after": parse_cursor(after),
        "upto": parse_cursor(upto),
    }


async def missing(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    table: str,
    days: int = 0,
    ch: _CHClient | None = None,
) -> int:
    """The index rows a range lacks in `table`, the index table or its staging table: one
    for each servable chunk row of the width. `days` is always 0: no chunk row
    expires."""
    params = _range_params(org, namespace, model, dim, after, upto)
    return await index_store.source_count(_reads(table).missing, params, ch)


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    after: str,
    upto: str,
    rows: int,
    table: str,
    days: int = 0,
    ch: _CHClient | None = None,
) -> None:
    """Copy at most `rows` of those index rows into `table`, the index table or its
    staging table, inside ClickHouse, at the `background` traffic class's priority."""
    params = _range_params(org, namespace, model, dim, after, upto)
    await index_store.fill(_reads(table).fill, {**params, "rows": rows}, ch)


async def counts(
    org: str,
    namespace: str,
    *,
    model: str,
    after: str,
    upto: str | None,
    days: int = 0,
    grace_s: int = 0,
    table: str,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """The rows of the index table `table` of the cursors after `after` up to `upto`,
    or of every cursor after `after` for None: how many (`n`), their distinct keys
    (`keys`) and the dead rows among them (`dead`). None expires (`expired` is 0)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "model": model,
        "after": parse_cursor(after),
    }
    if upto is not None:
        params["upto"] = parse_cursor(upto)
    MEMORY_CHUNK_INDEX.checked_table(table)
    return await index_store.walk_counts(COUNTS_TAIL if upto is None else COUNTS, params, ch)


async def partition_ids(
    org: str, namespace: str, *, model: str, table: str, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's partitions of `model` in `table`, the index table or
    its staging table, checked to be hexadecimal before they name a partition."""
    reads = _reads(table)
    rows = await (ch or _default_client()).query_all(
        reads.partition_ids, params={"org": org, "ns": namespace, "model": model}
    )
    return staging.checked_ids(reads.table, (str(r["partition_id"]) for r in rows))


async def parts(
    org: str, namespace: str, *, model: str, table: str, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The index's active parts on the replica that answers: how many (`parts`), their
    rows (`n`), the rescoring estimate (`estimate`), their bytes on disk (`disk_bytes`)
    and each part's rows (`part_rows`)."""
    ch = ch or _default_client()
    out: dict[str, Any] = {"parts": 0, "n": 0, "estimate": 0, "disk_bytes": 0, "part_rows": []}
    ids = await partition_ids(
        org, namespace, model=model, table=MEMORY_CHUNK_INDEX.checked_table(table), ch=ch
    )
    if not ids:
        return out
    row = await ch.query_one(
        PARTS,
        {
            "table": MEMORY_CHUNK_INDEX.index_name,
            "ids": ids,
            "graph_rows": RESCORED_ROWS_PER_GRAPH,
        },
    )
    if row:
        for name in ("parts", "n", "estimate", "disk_bytes"):
            out[name] = int(row[name] or 0)
        out["part_rows"] = [int(n) for n in row["part_rows"] or ()]
    return out


def _key(row: Mapping[str, Any]) -> Key:
    return (
        str(row["session_id"]),
        int(row["chunk_index"]),
        str(row["sha"]),
        int(row["version"]),
    )


async def stored_key(
    org: str, namespace: str, *, model: str, table: str, ch: _CHClient | None = None
) -> Key | None:
    """The key of one stored vector of the namespace in `table`, the index table or its
    staging table; None when it holds none."""
    params = {"org": org, "ns": namespace, "model": model}
    return await index_store.first_key(_reads(table).sample_one, params, _key, ch)


async def staging_sample(
    org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
) -> list[Key]:
    """The keys of up to `vectors` stored vectors of the staging table, each once,
    spread by the hash of the key."""
    params = {"org": org, "ns": namespace, "model": model, "n": vectors}
    return await index_store.keys(SAMPLE_STAGING, params, _key, ch)


async def staging_held_keys(
    org: str, namespace: str, *, model: str, keys: Sequence[Key], ch: _CHClient | None = None
) -> int:
    """How many of `keys` the staging table holds."""
    params = {"org": org, "ns": namespace, "model": model, "keys": list(keys)}
    return await index_store.held_keys(HELD_KEYS_STAGING, params, ch)


def _stored_params(org: str, namespace: str, model: str, of: Key) -> dict[str, Any]:
    session_id, chunk_index, content_sha256, version = of
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "of_session": session_id,
        "of_index": chunk_index,
        "of_sha": content_sha256,
        "of_v": version,
    }


async def warm(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    table: str,
    ch: _CHClient | None = None,
) -> dict[str, float]:
    """Load the namespace's graph in the index table `table` on every replica with a
    candidate read of the stored vector of the key `of`; each replica that returned
    candidates, with its clock's time then. The read has `seconds`."""
    MEMORY_CHUNK_INDEX.checked_table(table)
    return await index_store.warm(
        WARM_EACH,
        {**_stored_params(org, namespace, model, of), "c": count},
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )


async def candidates(
    org: str,
    namespace: str,
    *,
    model: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The chunk row keys of the namespace's `count` index rows nearest to `vector`,
    nearest first, each with its exact distance and its rows among them (`n`): a
    search's read through the namespace's chunk graph (`index_store.graph_read`)."""
    return await index_store.graph_read(
        CANDIDATES,
        {"org": org, "ns": namespace, "model": model, "q": list(vector), "c": count},
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )


async def index_rows_count(
    org: str, namespace: str, *, model: str, ch: _Reads | None = None
) -> int:
    """The rows of the namespace's partition of the index table (`INDEX_ROWS`)."""
    return await index_store.count(INDEX_ROWS, {"org": org, "ns": namespace, "model": model}, ch)


async def kept_count(
    org: str,
    namespace: str,
    *,
    model: str,
    terms: Sequence[str],
    params: Mapping[str, Any],
    ch: _Reads | None = None,
) -> int:
    """The rows of the namespace's partition of the index table that every one of a
    search's identity `terms` keeps, with the `params` they name (`kept_sql`)."""
    sql = kept_sql(terms)
    return await index_store.count(sql, {**params, "org": org, "ns": namespace, "model": model}, ch)


def kept_sql(terms: Sequence[str]) -> str:
    """The count of the namespace's index rows under `terms`, over the agent, the user
    and the session, which every row of a chunk holds as its source row does. It fails
    past `FILTER_COUNT_SECONDS`."""
    return (
        f"SELECT count() AS n FROM {_INDEX} WHERE {_OF_INDEX} AND "
        f"{' AND '.join(terms)} {_COUNT_SETTINGS}"
    )


async def graph_rows(
    org: str, namespace: str, *, model: str, dim: int, ch: _CHClient | None = None
) -> int:
    """The rows the namespace's chunk graph of `model` at `dim` holds once built
    (`GRAPH_ROWS`)."""
    params = {"org": org, "ns": namespace, "model": model, "dim": dim}
    return await index_store.source_count(GRAPH_ROWS, params, ch)


async def staging_load_probe(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> str:
    """Load the namespace's staging graph with a candidate read of the stored vector of
    the key `of`; the replica that ran it. The read has `seconds`."""
    rows = await index_store.graph_read(
        LOAD_PROBE_STAGING,
        {**_stored_params(org, namespace, model, of), "c": count},
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )
    return str(rows[0]["replica"]) if rows else ""


async def staging_nearest_keys(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    keys: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The nearest `keys` rows among the `count` candidates of the stored vector of `of`
    in the staging table, without the rows of its own chunk."""
    rows = await index_store.graph_read(
        NEAREST_KEYS_STAGING,
        {**_stored_params(org, namespace, model, of), "c": count, "k": keys},
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )
    return index_store.distances(rows, _key)


async def staging_exact_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    of: Key,
    count: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The keys of the `count` servable chunk rows the staging table holds a row of,
    nearest to the stored vector of `of` by the exact scan of the source, without its
    own chunk."""
    params = {**_stored_params(org, namespace, model, of), "dim": dim, "k": count}
    return await index_store.exact_read(EXACT_NEIGHBOURS_STAGING, params, _key, ch)


async def indexed(*, ch: _CHClient | None = None) -> list[tuple[str, str, str, bool]]:
    """Each (index table, org, namespace) where the index table holds a row of the
    namespace, and whether a `method` row names it: a method written before the read
    keeps its namespace's partitions. The chunk index has one graph table."""
    return await index_store.indexed(INDEXED_NAMED, _INDEX, ch)

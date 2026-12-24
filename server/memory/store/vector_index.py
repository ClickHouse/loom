"""The statements of a namespace's memory vector index: the rows a write copies into
`loom.memory_vectors`, what the index build (`server/core/vectors/index/build.py`) sends
on `loom.memory_embeddings`, the index table and its staging table,
`loom.memory_vectors_staging`, as `server/knowledge/store/vector_index.py` sends them
for the document index. The module is the build's `IndexStore`. The statements on
`loom.memory_vector_state` are core's (`server/core/vectors/index/state.py`).

Every insert into `loom.memory_vectors` carries `materialize_skip_indexes_on_insert =
0`: the part is written without its graph, so the statement costs what the embeddings
insert beside it costs, and a merge builds the graph. A part without a graph is
scanned. A write sends its index rows before its search documents, in blocks of at
most 100 index partitions: a write that cannot send them fails before a search document
goes in.

The source is read `FINAL`, and its row predicate is a `WHERE` term, which ClickHouse
applies after the versions collapse: the statements set `optimize_move_to_prewhere_if_final
= 0` and `use_skip_indexes_if_final = 0`, so no profile moves it before the collapse,
where it would pick an older version under a deleted head.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core.ch import statement_timeout
from server.core.ch_class_settings import traffic_class_settings
from server.core.ch_writes import partition_blocks
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import state as index_state
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.domain import (
    COUNT_NAMES,
    FILL_TIME_LIMIT_SECONDS,
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
)
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_index import (
    INDEX_COLUMNS,
    MEMORY_INDEX,
    Key,
    index_rows,
    partition,
)

INDEX_INSERT_SETTINGS: dict[str, Any] = {
    "async_insert": 0,
    "wait_for_async_insert": 1,
    "materialize_skip_indexes_on_insert": 0,
}
# Every read of the source under `FINAL`: the row predicate stays after the collapse.
SOURCE_SETTINGS: dict[str, Any] = {
    "optimize_move_to_prewhere_if_final": 0,
    "use_skip_indexes_if_final": 0,
}

_COLUMNS = ", ".join(INDEX_COLUMNS)
_INDEX = MEMORY_INDEX.index_table
_STAGING = MEMORY_INDEX.staging_table
_OF_INDEX = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
# A row's key and a walk's cursor. The scope is compared as text, in the order its
# enum gives ('private' before 'shared').
_KEY = "toString(scope), agent, user_id, session_id, memory_key, version"
# The key as a statement returns it, the scope under a name of its own: an alias named
# `scope` would shadow the column in the statement's filters.
_KEY_SELECT = "toString(scope) AS scope_name, agent, user_id, session_id, memory_key, version"
_NAMED_KEY = "scope_name, agent, user_id, session_id, memory_key, version"
_CURSOR = "(toString(scope), agent, user_id, session_id, memory_key)"
_CURSOR_TYPE = "Tuple(String, String, String, String, String)"
_AFTER = f"{_CURSOR} > {{after:{_CURSOR_TYPE}}}"
_RANGE = f"{_AFTER} AND {_CURSOR} <= {{upto:{_CURSOR_TYPE}}}"
# The row predicate's fixed terms (`vector_index.servable`), then the model and width
# the build names.
_SERVABLE = (
    "tombstoned_at IS NULL AND "
    + served_status_sql()
    + " AND memory_type NOT IN ("
    + ", ".join(f"'{t}'" for t in excluded_from_unfiltered_search())
    + ") AND embedding_model = {model:String}"
)
_INDEXABLE = (
    f"{_SERVABLE} AND embedding_dim = {{dim:UInt16}} AND length(embedding) = {{dim:UInt16}}"
)
_SOURCE = "loom.memory_embeddings FINAL WHERE org = {org:String} AND namespace = {ns:String}"

# Where a batch that starts after `after` ends: the cursor of the last of the next `n`
# source rows of the model, and how many there were.
BATCH_END = (
    f"SELECT max(c) AS upto, count() AS n FROM (SELECT {_CURSOR} AS c "
    f"FROM loom.memory_embeddings WHERE {_OF_INDEX} AND c > {{after:{_CURSOR_TYPE}}} "
    "ORDER BY c LIMIT {n:UInt32})"
)


def _missing_rows(table: str) -> str:
    """The servable heads of a range that hold no row in `table`. One row per key: FINAL
    leaves a key's head alone."""
    return (
        f"FROM {_SOURCE} AND {_RANGE} AND {_INDEXABLE} AND ({_KEY}) NOT IN ("
        f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX} AND {_RANGE})"
    )


# The fill: the rows of at most `rows` of those heads, copied inside ClickHouse. The
# rows keep their source's retention stamps: a copy within one (org, namespace).
_FILL_COLUMNS = ", ".join((*INDEX_COLUMNS, *STAMP_COLUMNS))


def _fill(table: str) -> str:
    return (
        f"INSERT INTO {table} ({_FILL_COLUMNS}) SELECT {_FILL_COLUMNS} "
        f"{_missing_rows(table)} LIMIT {{rows:UInt32}}"
    )


MISSING = f"SELECT count() AS n {_missing_rows(_INDEX)}"
FILL = _fill(_INDEX)
MISSING_STAGING = f"SELECT count() AS n {_missing_rows(_STAGING)}"
FILL_STAGING = _fill(_STAGING)
# How much sooner than FILL_TIME_LIMIT_SECONDS a fill statement is stopped, as for the
# document index.
# not a setting: the wait before a drop is derived from the same limit.
FILL_COMMIT_MARGIN_SECONDS = 20
FILL_SECONDS = FILL_TIME_LIMIT_SECONDS - FILL_COMMIT_MARGIN_SECONDS
FILL_SETTINGS: dict[str, Any] = {
    **INDEX_INSERT_SETTINGS,
    **SOURCE_SETTINGS,
    "max_execution_time": FILL_SECONDS,
}


def _counts(span: str) -> str:
    """The index rows of a range, their distinct keys, and their dead rows: those that
    are not the servable head of their key."""
    return (
        f"SELECT count() AS n, uniqExact({_KEY}) AS keys, countIf(({_KEY}) NOT IN ("
        f"SELECT {_KEY} FROM {_SOURCE} AND {span} AND {_SERVABLE})) AS dead "
        f"FROM loom.memory_vectors WHERE {_OF_INDEX} AND {span}"
    )


# A walk counts the index one batch of the cursor at a time, so no statement reads the
# whole partition.
COUNTS = _counts(_RANGE)
# Past the last cursor that holds a source row: the rows of keys that are gone lie there.
COUNTS_TAIL = _counts(_AFTER)
COUNTS_SETTINGS: dict[str, Any] = {**SOURCE_SETTINGS, "max_execution_time": FILL_TIME_LIMIT_SECONDS}


def _partition_ids(table: str) -> str:
    return (
        "SELECT DISTINCT _partition_id AS partition_id, toString(scope) AS scope "
        f"FROM {table} WHERE {_OF_INDEX} ORDER BY partition_id"
    )


PARTITION_IDS = _partition_ids(_INDEX)
PARTITION_IDS_STAGING = _partition_ids(_STAGING)
# The active parts of those partitions on the replica that answers, by partition, as
# `server/knowledge/store/vector_index.py` reads them for the document index.
PARTS = (
    "SELECT partition_id, count() AS parts, sum(rows) AS n, "
    "sum(if(secondary_indices_uncompressed_bytes > 0, least(rows, {graph_rows:UInt32}), rows)) "
    "AS estimate, groupArray(rows) AS part_rows, "
    "sum(bytes_on_disk) AS disk_bytes FROM system.parts "
    "WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)} GROUP BY partition_id"
)
# The staging table's statements of the build, as the document index's: its parts by
# partition, the mutation that builds a partition's graphs and its state, the swap of
# a partition into the index table, and the namespaces that hold staging rows.
STAGING_PARTS = (
    "SELECT partition_id, count() AS parts, sum(rows) AS n, "
    "countIf(secondary_indices_uncompressed_bytes > 0) AS graphs, groupArray(rows) AS part_rows "
    "FROM system.parts WHERE database = currentDatabase() AND table = {table:String} AND active "
    "AND partition_id IN {ids:Array(String)} GROUP BY partition_id ORDER BY partition_id"
)
MATERIALIZE = (
    f"ALTER TABLE {_STAGING} MATERIALIZE INDEX embedding_hnsw IN PARTITION ID {{pid:String}}"
)
MATERIALIZE_STATE = (
    "SELECT count() AS n, min(is_done) AS done, "
    "anyIf(latest_fail_reason, latest_fail_reason != '') AS failure FROM system.mutations "
    "WHERE database = currentDatabase() AND table = {table:String} "
    "AND position(command, 'MATERIALIZE INDEX embedding_hnsw') > 0 "
    "AND position(command, concat('PARTITION ID \\'', {pid:String}, '\\'')) > 0 "
    "AND create_time >= toDateTime(parseDateTime64BestEffortOrZero({since:String}, 3, 'UTC'))"
)
REPLACE = f"ALTER TABLE {_INDEX} REPLACE PARTITION ID {{pid:String}} FROM {_STAGING}"
STAGED = f"SELECT org, namespace FROM {_STAGING} GROUP BY org, namespace ORDER BY org, namespace"


def _sample(table: str) -> str:
    return f"SELECT {_KEY_SELECT} FROM {table} WHERE {_OF_INDEX}"


_KEY_TYPE = "Tuple(String, String, String, String, String, UInt64)"
# The key of one stored vector of the index or of its staging table, and of a spread of
# the staging table's, which the recall check scores the graphs on; and how many of the
# keys a check kept the staging table holds.
SAMPLE_ONE = f"{_sample(_INDEX)} LIMIT 1"
SAMPLE_ONE_STAGING = f"{_sample(_STAGING)} LIMIT 1"
SAMPLE_STAGING = f"{_sample(_STAGING)} ORDER BY cityHash64({_KEY}), {_KEY} LIMIT {{n:UInt32}}"
HELD_KEYS_STAGING = (
    f"SELECT uniqExact({_KEY}) AS n FROM {_STAGING} WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array({_KEY_TYPE})}}"
)
# The build's own reads search for a vector the index stores, named by its key, as
# the document index's do: the vector is a scalar subquery, so none passes through the
# process, and a key that left the index fails the statement.
_OF_KEY = (
    "({of_scope:String}, {of_agent:String}, {of_user:String}, {of_session:String}, "
    "{of_key:String}, {of_v:UInt64})"
)
_OF_IDENTITY = (
    "({of_scope:String}, {of_agent:String}, {of_user:String}, {of_session:String}, {of_key:String})"
)


def _stored_vector(table: str) -> str:
    return (
        f"(SELECT any(CAST(embedding AS Array(Float32))) FROM {table} "
        f"WHERE {_OF_INDEX} AND ({_KEY}) = {_OF_KEY})"
    )


def _candidates_of_stored(table: str) -> str:
    """The candidates of the stored vector through the graph of its own partition. The
    `WHERE` holds partition-key columns only, so ClickHouse filters nothing after the
    graph."""
    return (
        f"WITH {_stored_vector(table)} AS q SELECT {_KEY_SELECT}, "
        f"cosineDistance(embedding, q) AS distance "
        f"FROM {table} WHERE {_OF_INDEX} AND scope = {{of_scope:String}} "
        "ORDER BY distance ASC LIMIT {c:UInt32}"
    )


CANDIDATES_OF_STORED = _candidates_of_stored(_INDEX)
# What the recall check keeps of the candidates of a stored vector of the staging
# table: the nearest `k` rows, without the rows of the key the vector came from. A
# dead row takes one of the spare keys.
NEAREST_KEYS_STAGING = (
    f"SELECT {_NAMED_KEY}, distance FROM ({_candidates_of_stored(_STAGING)}) "
    "WHERE (scope_name, agent, user_id, session_id, memory_key) != "
    f"{_OF_IDENTITY} ORDER BY distance ASC, {_NAMED_KEY} LIMIT 1 BY {_NAMED_KEY} "
    "LIMIT {k:UInt32}"
)
# The nearest servable heads of that vector in its scope by the exact scan of the
# source, the vector's own key left out: what the recall check compares with. Only the
# heads the staging table holds a row of, as the document index's check reads them.
EXACT_NEIGHBOURS_STAGING = (
    f"SELECT {_KEY_SELECT}, cosineDistance(embedding, {_stored_vector(_STAGING)}) AS distance "
    f"FROM {_SOURCE} AND scope = {{of_scope:String}} AND {_INDEXABLE} "
    f"AND {_CURSOR} != {_OF_IDENTITY} "
    f"AND ({_KEY}) IN (SELECT {_KEY} FROM {_STAGING} WHERE {_OF_INDEX}) "
    f"ORDER BY distance ASC, {_NAMED_KEY} LIMIT {{k:UInt32}}"
)
# The candidate read of a stored vector through the graphs of every staging partition
# of the namespace, counted on the replica that runs it: it loads them there, which
# the build measures the cache's growth by.
LOAD_PROBE_STAGING = (
    f"SELECT hostName() AS replica, count() AS n FROM (WITH {_stored_vector(_STAGING)} AS q "
    f"SELECT cosineDistance(embedding, q) AS distance FROM {_STAGING} "
    f"WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}})"
)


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
# The namespaces that hold a row of the index table and no `method` row.
ORPHANS = (
    "SELECT org, namespace FROM "
    "(SELECT org, namespace FROM loom.memory_vectors GROUP BY org, namespace) "
    "WHERE (org, namespace) NOT IN (SELECT org, namespace FROM loom.memory_vector_state FINAL "
    f"WHERE slot = '{METHOD}') ORDER BY org, namespace"
)
_HEX = re.compile(r"[0-9a-f]+")


# --- The writes ---


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Index rows, in blocks of at most 100 index partitions: one write's rows span
    as many partitions as the orgs and namespaces of its batch."""
    client = ch or _default_client()
    for block in partition_blocks(rows, partition):
        await client.insert("loom.memory_vectors", block, settings=INDEX_INSERT_SETTINGS)


# The model and width each namespace of an org takes index rows of, by org.
Targets = dict[str, dict[str, tuple[str, int]]]


async def read_targets(rows: Sequence[Mapping[str, Any]]) -> Targets:
    """The index targets of the orgs of a batch of `loom.memory_embeddings` rows, from
    each org's cached state (`index_state.index_targets`), the orgs read concurrently.
    An org whose state cannot be read takes none: the build's walk copies its rows.
    With the index turned off for the deployment no statement is sent. A caller that
    holds locks to write the batch reads these once before it takes them, to warm the
    cache, and again inside them right before the index insert."""
    if switched_off():
        return {}
    orgs = sorted({str(r["org"]) for r in rows})
    found = await asyncio.gather(*(index_state.index_targets(MEMORY_INDEX, org) for org in orgs))
    return {org: targets for org, targets in zip(orgs, found, strict=True) if targets}


async def write_index_rows(
    rows: Sequence[dict[str, Any]], targets: Targets, *, ch: _CHClient | None = None
) -> None:
    """The index rows of a batch of `loom.memory_embeddings` rows, sent before the batch
    itself: every row that meets the row predicate, of a namespace `targets` names
    (`read_targets`, `vector_index.index_rows`)."""
    out: list[dict[str, Any]] = []
    for org, of_org in targets.items():
        out += index_rows((r for r in rows if r["org"] == org), targets=of_org)
    if out:
        await insert_index_rows(out, ch=ch)


# --- The index build ---


def _cursor(raw: str) -> tuple[str, str, str, str, str]:
    """A walk's cursor as the statements bind it; the start for ''."""
    if not raw:
        return ("", "", "", "", "")
    scope, agent, user_id, session_id, memory_key = json.loads(raw)
    return str(scope), str(agent), str(user_id), str(session_id), str(memory_key)


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The cursor a batch of about `rows` source rows after `after` ends at, and whether
    it is the namespace's last. ('', True) when no row follows `after`."""
    row = await (ch or _default_client()).query_one(
        BATCH_END,
        {"org": org, "ns": namespace, "model": model, "after": _cursor(after), "n": rows},
    )
    n = int((row or {}).get("n") or 0)
    return (json.dumps(list(row["upto"])) if row and n else "", n < rows)


def _range_params(
    org: str, namespace: str, model: str, dim: int, after: str, upto: str
) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "dim": dim,
        "after": _cursor(after),
        "upto": _cursor(upto),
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
    """The servable heads of a range that hold no index row, or no row of the staging
    table with `staging`."""
    rows = await (ch or _default_client()).query_all(
        _BUILD_READS[staging].missing,
        _range_params(org, namespace, model, dim, after, upto),
        settings=SOURCE_SETTINGS,
    )
    return int(rows[0]["n"] or 0) if rows else 0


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
    """Copy the index rows of at most `rows` of those heads into the index table, or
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
    """The index rows of the cursors after `after` up to `upto`, or of every cursor
    after `after` for None: how many (`n`), their distinct keys (`keys`) and the dead
    rows among them (`dead`)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "after": _cursor(after)}
    with statement_timeout(FILL_TIME_LIMIT_SECONDS):
        rows = await (ch or _default_client()).query_all(
            COUNTS_TAIL if upto is None else COUNTS,
            params=params if upto is None else {**params, "upto": _cursor(upto)},
            settings=COUNTS_SETTINGS,
        )
    return {name: int(rows[0][name]) for name in COUNT_NAMES}


async def _scopes(
    org: str, namespace: str, model: str, staging: bool, ch: _CHClient
) -> dict[str, str]:
    """The scope of each of the namespace's partitions of `model` in the index table, or
    the staging table with `staging`, by partition id, read under the namespace's own
    predicate and checked to be hexadecimal before it names a partition."""
    rows = await ch.query_all(
        _BUILD_READS[staging].partition_ids, params={"org": org, "ns": namespace, "model": model}
    )
    scopes = {str(r["partition_id"]): str(r["scope"]) for r in rows}
    if not all(_HEX.fullmatch(i) for i in scopes):
        table = _STAGING if staging else _INDEX
        raise ValueError(f"{table} returned a partition id that is not hexadecimal")
    return scopes


async def partition_ids(
    org: str, namespace: str, *, model: str, staging: bool = False, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's partitions of `model` in the index table, or the
    staging table with `staging`: one per scope."""
    return sorted(await _scopes(org, namespace, model, staging, ch or _default_client()))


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
        STAGING_PARTS, params={"table": MEMORY_INDEX.staging_name, "ids": ids}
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
    created at or after `since`: how many (`n`), whether every one is done (`done`), and
    the reason one last failed (`failure`, '' with none)."""
    row = await (ch or _default_client()).query_one(
        MATERIALIZE_STATE, {"table": MEMORY_INDEX.staging_name, "pid": pid, "since": since}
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
    index table's partition of that id, within a fill statement's limit."""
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
    rows (`n`), the rescoring estimate (`estimate`), their bytes on disk (`disk_bytes`),
    each part's rows (`part_rows`), and the rows of each scope's partition
    (`partition_rows`), which a search compares its candidates with. The partition ids
    are read under the namespace's own predicate and checked to be hexadecimal before
    they name a partition."""
    ch = ch or _default_client()
    scopes = await _scopes(org, namespace, model, False, ch)
    names = ("parts", "n", "estimate", "disk_bytes")
    out: dict[str, Any] = dict.fromkeys(names, 0)
    out["part_rows"] = []
    out["partition_rows"] = {}
    if not scopes:
        return out
    found = await ch.query_all(
        PARTS,
        params={
            "table": MEMORY_INDEX.index_name,
            "ids": sorted(scopes),
            "graph_rows": RESCORED_ROWS_PER_GRAPH,
        },
    )
    for r in found:
        for name in names:
            out[name] += int(r[name] or 0)
        out["part_rows"] += [int(n) for n in r["part_rows"] or ()]
        out["partition_rows"][scopes[str(r["partition_id"])]] = int(r["n"] or 0)
    return out


def _key(row: dict[str, Any]) -> Key:
    return (
        str(row["scope_name"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        int(row["version"]),
    )


async def stored_key(
    org: str, namespace: str, *, model: str, staging: bool = False, ch: _CHClient | None = None
) -> Key | None:
    """The key of one stored vector of the index, or of the staging table with
    `staging`; None when it holds none."""
    row = await (ch or _default_client()).query_one(
        _BUILD_READS[staging].sample_one, {"org": org, "ns": namespace, "model": model}
    )
    return _key(row) if row else None


async def sample(
    org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
) -> list[Key]:
    """The keys of up to `vectors` stored vectors of the staging table, spread by the
    hash of the key."""
    rows = await (ch or _default_client()).query_all(
        SAMPLE_STAGING, params={"org": org, "ns": namespace, "model": model, "n": vectors}
    )
    return [_key(r) for r in rows]


async def held_keys(
    org: str, namespace: str, *, model: str, keys: Sequence[Key], ch: _CHClient | None = None
) -> int:
    """How many of `keys` the staging table holds."""
    row = await (ch or _default_client()).query_one(
        HELD_KEYS_STAGING, {"org": org, "ns": namespace, "model": model, "keys": list(keys)}
    )
    return int((row or {}).get("n") or 0)


def _distances(rows: list[dict[str, Any]]) -> dict[Key, float]:
    """Each row's key with its distance, in the rows' order."""
    return {_key(r): float(r["distance"]) for r in rows}


def _search_settings(candidate_list: int, seconds: int) -> dict[str, Any]:
    return {
        "vector_search_with_rescoring": 1,
        "hnsw_candidate_list_size_for_search": candidate_list,
        "max_execution_time": seconds,
    }


def _stored_params(org: str, namespace: str, model: str, of: Key) -> dict[str, Any]:
    scope, agent, user_id, session_id, memory_key, version = of
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "of_scope": scope,
        "of_agent": agent,
        "of_user": user_id,
        "of_session": session_id,
        "of_key": memory_key,
        "of_v": version,
    }


async def candidates_of_stored(
    org: str,
    namespace: str,
    *,
    model: str,
    of: Key,
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `count` index rows of the stored vector's partition nearest to it, nearest
    first, each with its exact distance. The read has `seconds`."""
    with statement_timeout(seconds):
        return await (ch or _default_client()).query_all(
            CANDIDATES_OF_STORED,
            params={**_stored_params(org, namespace, model, of), "c": count},
            settings=_search_settings(candidate_list, seconds),
        )


async def load_probe(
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
    """Load the graphs of every staging partition of the namespace with a candidate read
    of the stored vector of the key `of`; the replica that ran it. The read has
    `seconds`."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            LOAD_PROBE_STAGING,
            params={**_stored_params(org, namespace, model, of), "c": count},
            settings=_search_settings(candidate_list, seconds),
        )
    return str(rows[0]["replica"]) if rows else ""


async def nearest_keys(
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
    """The nearest `keys` rows among the `count` candidates of the stored vector of
    `of` in the staging table, without the rows of its own key."""
    with statement_timeout(seconds):
        rows = await (ch or _default_client()).query_all(
            NEAREST_KEYS_STAGING,
            params={**_stored_params(org, namespace, model, of), "c": count, "k": keys},
            settings=_search_settings(candidate_list, seconds),
        )
    return _distances(rows)


async def exact_neighbours(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    of: Key,
    count: int,
    ch: _CHClient | None = None,
) -> dict[Key, float]:
    """The keys of the `count` servable heads the staging table holds nearest to its
    stored vector of `of`, in its scope by the exact scan, without its own key."""
    rows = await (ch or _default_client()).query_all(
        EXACT_NEIGHBOURS_STAGING,
        params={**_stored_params(org, namespace, model, of), "dim": dim, "k": count},
        settings=SOURCE_SETTINGS,
    )
    return _distances(rows)


async def orphans(*, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """Every (org, namespace) that holds a row of the index table and no `method` row."""
    rows = await (ch or _default_client()).query_all(ORPHANS)
    return [(str(r["org"]), str(r["namespace"])) for r in rows]

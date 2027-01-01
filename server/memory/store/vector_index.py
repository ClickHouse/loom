"""The statements of a namespace's memory vector index: the rows a write copies into
`loom.memory_vectors`, what the index build (`server/core/vectors/index/build.py`) sends
on `loom.memory_embeddings`, the index table and its staging table,
`loom.memory_vectors_staging`, as `server/knowledge/store/vector_index.py` sends them
for the document index. The module is the build's `IndexStore`. The statements on
`loom.memory_vector_state` are core's (`server/core/vectors/index/state.py`), and so are
the ones on the staging table that every plane shares
(`server/core/vectors/index/staging.py`).

A version takes a value row, and a key row when its key vector has the build's width
too. A write sends key rows once every live process runs the key leg's migration
(`key_leg`), so no build of the release before counts one as a second row of its key. A
build's walk always copies both legs: no build moves on while such a process is live
(`MEMORY_INDEX.migration`).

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

Every row carries its search document's `created_at` and retention stamps, and both
tables take the TTL of `loom.memory_embeddings`, so a row expires with its source. In a
namespace whose rows expire, the build copies no head past its expiry and counts the
rows a TTL merge left past it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, Final, NamedTuple

from server.core import instances
from server.core.repo_base import _CHClient, _default_client, _Reads
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.vectors.index import staging
from server.core.vectors.index import state as index_state
from server.core.vectors.index import warm as warm_replicas
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.domain import (
    METHOD,
    RESCORED_ROWS_PER_GRAPH,
    SOURCE_SETTINGS,
    UNEXPIRED_SQL,
    count_columns,
    expiry_params,
)
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_copy import COPY_TABLE, copy_rows
from server.memory.domain.vector_index import (
    COPIED_COLUMNS,
    KEY_LEG_MIGRATION,
    LEGS,
    MEMORY_INDEX,
    Key,
    Leg,
    index_rows,
    partition,
)
from server.memory.store import copy_writes, index_store

_INDEX = MEMORY_INDEX.index_table
_STAGING = MEMORY_INDEX.staging_table
# A build unit is one scope of a namespace (`MEMORY_INDEX.scopes`): every statement of the
# build reads and writes that scope's rows, a partition of each table.
_OF_INDEX = (
    "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String} "
    "AND scope = {scope:String}"
)
# A version's key, which its value row and its key row share. The scope is compared as
# text, in the order its enum gives ('private' before 'shared').
_VERSION = "toString(scope), agent, user_id, session_id, memory_key, version"
# A row's key: its version's, and its leg's.
_KEY = f"{_VERSION}, toString(leg)"
# The key as a statement returns it, the scope and the leg under names of their own: an
# alias named for its column would shadow the column in the statement's filters.
_KEY_SELECT = (
    "toString(scope) AS scope_name, agent, user_id, session_id, memory_key, version, "
    "toString(leg) AS leg_name"
)
_NAMED_KEY = "scope_name, agent, user_id, session_id, memory_key, version, leg_name"
_CURSOR = "(toString(scope), agent, user_id, session_id, memory_key)"
_CURSOR_TYPE = "Tuple(String, String, String, String, String)"
_AFTER = f"{_CURSOR} > {{after:{_CURSOR_TYPE}}}"
# A batch's range of the walk, which the memory copy's back-fill walks too (`vector_copy`).
RANGE = f"{_AFTER} AND {_CURSOR} <= {{upto:{_CURSOR_TYPE}}}"
# The row predicate's fixed terms (`vector_index.servable`), then the model and width
# the build names; the memory copy's heads take the same terms.
SERVABLE = (
    "tombstoned_at IS NULL AND "
    + served_status_sql()
    + " AND memory_type NOT IN ("
    + ", ".join(f"'{t}'" for t in excluded_from_unfiltered_search())
    + ") AND embedding_model = {model:String}"
)
# A vector's width is its array's size subcolumn: under FINAL, ClickHouse 26.11 and older
# read every vector for `length()`.
_INDEXABLE = f"{SERVABLE} AND embedding_dim = {{dim:UInt16}} AND embedding.size0 = {{dim:UInt16}}"
# Each leg's vector column, and the heads that take a row of it: a key row only beside a
# value row, for a key vector of the build's width.
_VECTOR: Final[Mapping[Leg, str]] = {"value": "embedding", "key": "memory_key_embedding"}
_KEY_WIDTH = "memory_key_embedding_dim = {dim:UInt16} AND memory_key_embedding.size0 = {dim:UInt16}"
_TAKES: Final[Mapping[Leg, str]] = {"value": _INDEXABLE, "key": f"{_INDEXABLE} AND {_KEY_WIDTH}"}
_OF_SOURCE = "org = {org:String} AND namespace = {ns:String} AND scope = {scope:String}"
_SOURCE = f"loom.memory_embeddings FINAL WHERE {_OF_SOURCE}"

# Where a batch that starts after `after` ends: the cursor of the last of the next `n`
# source rows of the model, and how many there were, of the scope a build unit walks, or
# of both scopes of the namespace, which the memory copy's back-fill walks (`batch_end`).
BATCH_END = (
    f"SELECT max(c) AS upto, count() AS n FROM (SELECT {_CURSOR} AS c "
    f"FROM loom.memory_embeddings WHERE {_OF_INDEX} AND c > {{after:{_CURSOR_TYPE}}} "
    "ORDER BY c LIMIT {n:UInt32})"
)
NAMESPACE_BATCH_END = (
    f"SELECT max(c) AS upto, count() AS n FROM (SELECT {_CURSOR} AS c "
    "FROM loom.memory_embeddings WHERE org = {org:String} AND namespace = {ns:String} "
    f"AND embedding_model = {{model:String}} AND c > {{after:{_CURSOR_TYPE}}} "
    "ORDER BY c LIMIT {n:UInt32})"
)


def _missing_rows(table: str, expiring: bool) -> str:
    """The rows of a range's servable heads that `table` lacks, of each leg a head takes,
    the leg under `leg_name`, and with `expiring` only those of heads not past their
    expiry, whose row would expire on arrival: one read of the source, whose heads ARRAY
    JOIN expands to their legs, and one set of the rows `table` holds. One head per key:
    FINAL leaves a key's head alone."""
    unexpired = f" AND {UNEXPIRED_SQL}" if expiring else ""
    return (
        "FROM loom.memory_embeddings FINAL ARRAY JOIN "
        f"arrayFilter(l -> l = 'value' OR ({_KEY_WIDTH}), ['value', 'key']) AS leg_name "
        f"WHERE {_OF_SOURCE} AND {RANGE} AND {_INDEXABLE}{unexpired} "
        f"AND ({_VERSION}, leg_name) NOT IN ("
        f"SELECT {_KEY} FROM {table} WHERE {_OF_INDEX} AND {RANGE})"
    )


def _missing(table: str, expiring: bool) -> str:
    return f"SELECT count() AS n {_missing_rows(table, expiring)}"


# The fill: the rows of at most `rows` of those heads, copied inside ClickHouse, each
# with its leg's vector. The rows keep their source's time and retention stamps: a copy
# within one (org, namespace). The vector goes under a name of its own: `embedding` would
# shadow the column the statement's filters read. A fill reads both vector columns of its
# range's heads and writes up to two rows a head: up to twice the vector bytes and rows of
# a fill of the value leg alone.
_PLAIN = ", ".join(c for c in (*COPIED_COLUMNS, *STAMP_COLUMNS) if c != "embedding")


def _fill(table: str, expiring: bool) -> str:
    return (
        f"INSERT INTO {table} ({_PLAIN}, embedding, leg) SELECT {_PLAIN}, "
        "if(leg_name = 'key', memory_key_embedding, embedding) AS vector, "
        f"leg_name {_missing_rows(table, expiring)} LIMIT {{rows:UInt32}}"
    )


MISSING = _missing(_INDEX, False)
FILL = _fill(_INDEX, False)
MISSING_STAGING = _missing(_STAGING, False)
FILL_STAGING = _fill(_STAGING, False)


def _counts(span: str, expiring: bool) -> str:
    """The index rows of a range, their distinct keys (a version's value row and key row
    are two), their dead rows: those whose version is not the servable head of its key,
    and with `expiring` the rows `{grace}` seconds past their expiry, the time a TTL
    merge may take to remove them, which are never dead (`COUNT_NAMES`)."""
    dead = f"({_VERSION}) NOT IN (SELECT {_VERSION} FROM {_SOURCE} AND {span} AND {SERVABLE})"
    return (
        f"SELECT count() AS n, uniqExact({_KEY}) AS keys, {count_columns(dead, expiring)} "
        f"FROM loom.memory_vectors WHERE {_OF_INDEX} AND {span}"
    )


# A walk counts the index one batch of the cursor at a time, so no statement reads the
# whole partition. Past the last cursor that holds a source row: the rows of keys that
# are gone lie there. By whether the range has an end and whether the namespace's rows
# expire.
_COUNTS: Final = {
    (tail, expiring): _counts(_AFTER if tail else RANGE, expiring)
    for tail in (False, True)
    for expiring in (False, True)
}
COUNTS, COUNTS_TAIL = _COUNTS[False, False], _COUNTS[True, False]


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


def _sample(table: str) -> str:
    return f"SELECT {_KEY_SELECT} FROM {table} WHERE {_OF_INDEX}"


_KEY_TYPE = "Tuple(String, String, String, String, String, UInt64, String)"
# The key of one stored vector of the index or of its staging table, and of a spread of
# the staging table's, which the recall check scores the graphs on; and how many of the
# keys a check kept the staging table holds.
SAMPLE_ONE = f"{_sample(_INDEX)} LIMIT 1"
SAMPLE_ONE_STAGING = f"{_sample(_STAGING)} LIMIT 1"
# The spread holds both legs in proportion to their rows, and at least
# `SAMPLE_PER_LEG` rows of each leg the table holds: the check scores each leg apart.
# Each branch is a bounded sort, the first rows of a leg and the first `n` of the table
# by the hash of the key, so no statement sorts the partition whole; a key two branches
# drew, or one the table holds twice, is kept once, at its first place.
SAMPLE_PER_LEG: Final = 10


def _spread(where: str, limit: str, rest: int) -> str:
    return (
        f"SELECT {_NAMED_KEY}, spread, {rest} AS rest FROM (SELECT {_KEY_SELECT}, "
        f"cityHash64({_KEY}) AS spread FROM {_STAGING} WHERE {_OF_INDEX}{where} "
        f"ORDER BY spread, {_NAMED_KEY} LIMIT {limit})"
    )


_FIRST_OF_EACH_LEG = " UNION ALL ".join(
    _spread(f" AND leg = '{leg}'", str(SAMPLE_PER_LEG), 0) for leg in LEGS
)
SAMPLE_STAGING = (
    f"SELECT {_NAMED_KEY} FROM ({_FIRST_OF_EACH_LEG} UNION ALL "
    f"{_spread('', '{n:UInt32}', 1)}) ORDER BY rest, spread, {_NAMED_KEY} "
    f"LIMIT 1 BY {_NAMED_KEY} LIMIT {{n:UInt32}}"
)
HELD_KEYS_STAGING = (
    f"SELECT uniqExact({_KEY}) AS n FROM {_STAGING} WHERE {_OF_INDEX} "
    f"AND ({_KEY}) IN {{keys:Array({_KEY_TYPE})}}"
)
# The build's own reads search for a vector the index stores, named by its key, as
# the document index's do: the vector is a scalar subquery, so none passes through the
# process, and a key that left the index fails the statement.
_OF_KEY = (
    "({of_scope:String}, {of_agent:String}, {of_user:String}, {of_session:String}, "
    "{of_key:String}, {of_v:UInt64}, {of_leg:String})"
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
    """The candidates of the stored vector through the graph of the scope's partition,
    which holds it. The `WHERE` holds partition-key columns only, so ClickHouse filters
    nothing after the graph."""
    return (
        f"WITH {_stored_vector(table)} AS q SELECT {_KEY_SELECT}, "
        f"cosineDistance(embedding, q) AS distance "
        f"FROM {table} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}"
    )


# What the recall check keeps of the candidates of a stored vector of the staging
# table: the nearest `k` rows of the vector's own leg, without the rows of the key the
# vector came from. The graph reads both legs of the partition, so the leg is filtered
# after it. A dead row takes one of the spare keys.
NEAREST_KEYS_STAGING = (
    f"SELECT {_NAMED_KEY}, distance FROM ({_candidates_of_stored(_STAGING)}) "
    "WHERE leg_name = {of_leg:String} AND (scope_name, agent, user_id, session_id, memory_key) "
    f"!= {_OF_IDENTITY} ORDER BY distance ASC, {_NAMED_KEY} LIMIT 1 BY {_NAMED_KEY} "
    "LIMIT {k:UInt32}"
)


def _exact_neighbours(leg: Leg) -> str:
    """The nearest servable heads of a stored vector of `leg` in its scope by the exact
    scan of the source's `leg` vectors, the vector's own key left out: what the recall
    check compares with. Only the heads the staging partition of that scope holds a
    `leg` row of, as the document index's check reads them."""
    return (
        f"SELECT toString(scope) AS scope_name, agent, user_id, session_id, memory_key, "
        f"version, '{leg}' AS leg_name, "
        f"cosineDistance({_VECTOR[leg]}, {_stored_vector(_STAGING)}) AS distance "
        f"FROM {_SOURCE} AND {_TAKES[leg]} AND {_CURSOR} != {_OF_IDENTITY} "
        f"AND ({_VERSION}, '{leg}') IN (SELECT {_KEY} FROM {_STAGING} WHERE {_OF_INDEX}) "
        f"ORDER BY distance ASC, {_NAMED_KEY} LIMIT {{k:UInt32}}"
    )


EXACT_NEIGHBOURS_STAGING: Final[Mapping[str, str]] = {leg: _exact_neighbours(leg) for leg in LEGS}


def _every_partition(table: str) -> str:
    """The candidate read of a stored vector through the graph of the scope's partition
    in `table`, which loads it on the replica that runs it."""
    return (
        f"WITH {_stored_vector(table)} AS q SELECT cosineDistance(embedding, q) AS distance "
        f"FROM {table} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}"
    )


# That read of the staging table, counted on the replica that runs it: the build
# measures the cache's growth by it.
LOAD_PROBE_STAGING = (
    f"SELECT hostName() AS replica, count() AS n FROM ({_every_partition(_STAGING)})"
)
# What each replica runs of the build's warm-up read (`warm`): that read of the index
# table.
WARM_EACH = warm_replicas.each_warmed(_every_partition(_INDEX))

# The candidates of a memory search through the graph of one scope's partition: the
# rows of either leg nearest to the query, then one per memory key, with the nearer of
# its rows' distances and how many rows the graph gave of it. The graph's own `WHERE`
# holds partition-key columns only, so ClickHouse filters nothing after the graph; a
# key's rows are folded after it. The distance is exact: the graph's candidates are
# rescored from the table's own full-precision column. A key may be proposed by a
# version that is no longer its head: the keyed read that ranks the candidates decides.
CANDIDATES = (
    "SELECT agent, user_id, session_id, memory_key, min(distance) AS distance, count() AS n "
    "FROM (SELECT agent, user_id, session_id, memory_key, "
    "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
    f"FROM {_INDEX} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}) "
    "GROUP BY agent, user_id, session_id, memory_key "
    "ORDER BY distance ASC, agent, user_id, session_id, memory_key"
)
# The same read of a write's conflict check, one row per index row with its leg, unfolded:
# the check weighs value vectors alone, so it keeps each key's nearest value row itself
# (`memory_vector_leg.peer_keys`), outside the graph statement as above.
LEG_ROWS = (
    "SELECT agent, user_id, session_id, memory_key, toString(leg) AS leg_name, "
    "cosineDistance(embedding, {q:Array(Float32)}) AS distance "
    f"FROM {_INDEX} WHERE {_OF_INDEX} ORDER BY distance ASC LIMIT {{c:UInt32}}"
)

# The settings of a search's filter count (`kept_count`): the source's, the text index's
# direct read off as on the fact statement, whose identity `PREWHERE` it shares, and the
# time limit of a search's counts (`scope_rows`, `kept_count`). They go in the
# statement's text, as `scope_rows`'s do.
FILTER_COUNT_SETTINGS: dict[str, Any] = {
    **SOURCE_SETTINGS,
    "query_plan_direct_read_from_text_index": 0,
    **index_store.COUNT_TIME,
}


def _scope_rows(terms: Sequence[str] = ()) -> str:
    """The value rows of one scope's partition of the index table that every one of
    `terms` keeps, dead ones included until the audit: one a version, the rows its graph
    proposes keys from, which a search weighs the share its narrowing terms keep
    against, and a write's conflict read the share its writer's user or session keeps.
    It reads the partition's `leg` column and the terms' own, where a count of the
    scope's heads would read the scope's rows through FINAL."""
    kept = "".join(f" AND {t}" for t in terms)
    return (
        f"SELECT count() AS n FROM {_INDEX} WHERE {_OF_INDEX} AND leg = 'value'{kept} "
        f"{index_store.settings_clause(index_store.COUNT_TIME)}"
    )


# The rows a scope's graph of a model and width holds once built: a value row for each
# servable head, and a key row beside it for a key vector of that width. A dry run of
# `hnsw` prices the graph by them.
GRAPH_ROWS = f"SELECT count() + countIf({_KEY_WIDTH}) AS n FROM {_SOURCE} AND {_INDEXABLE}"


# The build's statements that read or fill one table, by table, the index table or its
# staging table, and the same in a namespace whose rows expire: a walk's read of missing
# rows and its fill leave out the heads past their expiry.
_BUILD_READS: Final = {
    _INDEX: staging.BuildReads(_INDEX, MISSING, FILL, PARTITION_IDS, SAMPLE_ONE),
    _STAGING: staging.BuildReads(
        _STAGING, MISSING_STAGING, FILL_STAGING, PARTITION_IDS_STAGING, SAMPLE_ONE_STAGING
    ),
}
_WALK_READS: Final = staging.WalkReads(
    _BUILD_READS,
    {
        table: reads._replace(missing=_missing(table, True), fill=_fill(table, True))
        for table, reads in _BUILD_READS.items()
    },
)


# The namespaces that hold a row of the index table, each with whether it holds a
# `method` row of any build unit: the namespace's or a scope's.
INDEXED_NAMED = (
    "SELECT org, namespace, (org, namespace) IN (SELECT org, namespace FROM "
    "loom.memory_vector_state FINAL "
    f"WHERE {index_state.slot_is(index_state.unit_slots(MEMORY_INDEX, METHOD))}) AS named "
    "FROM (SELECT org, namespace FROM loom.memory_vectors GROUP BY org, namespace) "
    "ORDER BY org, namespace"
)


# --- The writes ---


async def insert_index_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Index rows, in blocks of at most 100 index partitions: one write's rows span
    as many partitions as the orgs and namespaces of its batch."""
    await index_store.insert(_INDEX, rows, partition, ch)


class Targets(NamedTuple):
    """Where a batch's index rows go: the model and width each build unit of an org,
    (namespace, scope), takes index rows of, by org, whether a version takes its key row
    beside its value row (`key_leg`), and the (org, namespace) pairs one of whose memory
    scopes takes `ivf`, whose rows of both scopes the coded copy `loom.memory_ivf` holds,
    each with the band they take there (`copy_bands`)."""

    orgs: dict[str, dict[tuple[str, str], tuple[str, int]]]
    key_leg: bool = False
    copy_bands: Mapping[tuple[str, str], int] = MappingProxyType({})


async def read_targets(rows: Sequence[Mapping[str, Any]]) -> Targets:
    """The index and copy targets of the orgs of a batch of `loom.memory_embeddings`
    rows, from each org's cached state (`index_state.index_targets`,
    `copy_writes.ivf_bands`, derived shadows among the copy's), the orgs read
    concurrently, and, when one takes rows, the key leg's gate (`key_leg`). While a
    process that builds each namespace whole is live (`index_state.whole_builds_live`,
    read once for the batch and only when an org has a scope whose method is `hnsw`), a
    scope with no target of its own takes the one of the graph that process serves for
    it, so that process's searches propose the batch's keys too. An org whose state
    cannot be read takes none: the build's walk, and the `ivf` build's audit, copy its
    rows. With the index turned off for the deployment the copies' targets alone are
    read. A caller that holds locks to write the batch reads these once before it takes
    them, to warm the caches, and again inside them right before the index insert, which
    reads no state of its own."""
    orgs = sorted({str(r["org"]) for r in rows})
    copy_bands = await copy_writes.ivf_bands(rows, MEMORY_INDEX, band_slot=copy_writes.BAND_SLOT)
    targets: dict[str, dict[tuple[str, str], tuple[str, int]]] = {}
    if not switched_off():
        found = await asyncio.gather(
            *(index_state.index_targets(MEMORY_INDEX, org) for org in orgs)
        )
        indexed = [(org, t) for org, t in zip(orgs, found, strict=True) if t is not None]
        if indexed:
            whole = await index_state.whole_builds_live(MEMORY_INDEX)
            chosen = ((org, t.whole if whole else t.own) for org, t in indexed)
            targets = {org: of_org for org, of_org in chosen if of_org}
    if not targets and not copy_bands:
        return Targets({})
    return Targets(targets, await key_leg(), copy_bands)


async def write_index_rows(
    rows: Sequence[dict[str, Any]], targets: Targets, *, ch: _CHClient | None = None
) -> None:
    """The copy and index rows of a batch of `loom.memory_embeddings` rows, sent before
    the batch itself: every row that meets the row predicate, of a build unit `targets`
    names, with its key row when `targets` takes the key leg (`read_targets`,
    `vector_index.index_rows`), and of a namespace whose copy takes its rows
    (`vector_copy.copy_rows`). Copy rows go in the fresh tier, under the namespace's band,
    and its `ivf` build moves them into its clusters, a derived shadow's in their label
    sets."""
    if targets.copy_bands:
        copies = copy_rows(rows, bands=targets.copy_bands, key_leg=targets.key_leg)
        await copy_writes.insert_copy_rows(COPY_TABLE, copies, ch=ch)
    out: list[dict[str, Any]] = []
    for org, of_org in targets.orgs.items():
        of_rows = (r for r in rows if r["org"] == org)
        out += index_rows(of_rows, targets=of_org, key_leg=targets.key_leg)
    if out:
        await insert_index_rows(out, ch=ch)


async def key_leg() -> bool:
    """Whether a write sends a version's key row: every live process of every deployment
    sharing the store runs the key leg's migration (`instances.fleet_at_cached`). A fleet
    that cannot be read writes no key row; a build's walk copies the rows a write left
    out."""
    return await instances.fleet_at_cached(KEY_LEG_MIGRATION)


# --- The index build ---


def parse_cursor(raw: str) -> tuple[str, str, str, str, str]:
    """A walk's cursor as the statements bind it; the start for ''."""
    if not raw:
        return ("", "", "", "", "")
    scope, agent, user_id, session_id, memory_key = json.loads(raw)
    return str(scope), str(agent), str(user_id), str(session_id), str(memory_key)


async def batch_end(
    org: str, namespace: str, *, model: str, after: str, rows: int, ch: _CHClient | None = None
) -> tuple[str, bool]:
    """The cursor a batch of about `rows` source rows of both scopes of the namespace
    after `after` ends at, and whether it is the namespace's last, as the memory copy's
    back-fill walks them (`vector_copy.FACTS`); a build unit walks its scope's alone
    (`ScopeStore.batch_end`). ('', True) when no row follows `after`."""
    params = {"org": org, "ns": namespace, "model": model, "after": parse_cursor(after)}
    return await index_store.batch_end(NAMESPACE_BATCH_END, params, rows, ch)


def _key(row: Mapping[str, Any]) -> Key:
    return (
        str(row["scope_name"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        int(row["version"]),
        str(row["leg_name"]),
    )


class ScopeStore:
    """The build's statements on one scope's partitions of a namespace's index
    (`build.IndexStore`, `MEMORY_INDEX.scopes`): each reads and writes the rows of
    `scope` alone, in the index table, its staging table and the source. A scope that is
    no build unit, the namespace-wide '' included, is refused: its statements would
    match no row."""

    def __init__(self, scope: str) -> None:
        if scope not in MEMORY_INDEX.scopes:
            raise ValueError(f"{MEMORY_INDEX.index_name} has no build unit of scope {scope!r}")
        self.scope = scope

    def _of(self, org: str, namespace: str, model: str) -> dict[str, Any]:
        return {"org": org, "ns": namespace, "model": model, "scope": self.scope}

    async def batch_end(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        after: str,
        rows: int,
        ch: _CHClient | None = None,
    ) -> tuple[str, bool]:
        """The cursor a batch of about `rows` source rows after `after` ends at, and
        whether it is the scope's last. ('', True) when no row follows `after`."""
        params = {**self._of(org, namespace, model), "after": parse_cursor(after)}
        return await index_store.batch_end(BATCH_END, params, rows, ch)

    def _range(
        self, org: str, namespace: str, model: str, dim: int, after: str, upto: str, days: int
    ) -> dict[str, Any]:
        return {
            **self._of(org, namespace, model),
            "dim": dim,
            "after": parse_cursor(after),
            "upto": parse_cursor(upto),
            **expiry_params(days),
        }

    async def missing(
        self,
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
        """The index rows a range lacks in `table`, the index table or its staging
        table: each servable head's value row, and its key row for a key vector of the
        width; in a namespace whose rows expire `days` after their `created_at`, those of
        heads not past it."""
        params = self._range(org, namespace, model, dim, after, upto, days)
        return await index_store.source_count(_WALK_READS.of(table, days).missing, params, ch)

    async def fill(
        self,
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
        staging table, inside ClickHouse: no vector passes through the process, and the
        part is written without its graph. The statement runs at the `background`
        traffic class's priority, below every read a request makes."""
        params = self._range(org, namespace, model, dim, after, upto, days)
        await index_store.fill(_WALK_READS.of(table, days).fill, {**params, "rows": rows}, ch)

    async def counts(
        self,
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
        """The rows of the index table `table` of the cursors after `after` up to
        `upto`, or of every cursor after `after` for None: how many (`n`), their distinct
        keys (`keys`), the dead rows among them (`dead`) and, in a namespace whose rows
        expire `days` after their `created_at`, those past it by `grace_s` too
        (`expired`)."""
        params: dict[str, Any] = {
            **self._of(org, namespace, model),
            "after": parse_cursor(after),
            **expiry_params(days, grace_s),
        }
        if upto is not None:
            params["upto"] = parse_cursor(upto)
        MEMORY_INDEX.checked_table(table)
        return await index_store.walk_counts(_COUNTS[upto is None, days > 0], params, ch)

    async def _partitions(
        self, org: str, namespace: str, model: str, table: str, ch: _CHClient
    ) -> dict[str, str]:
        """The scope's partitions of `model` in `table`, the index table or its staging
        table, each id with the scope it holds, read under the scope's own predicate and
        checked to be hexadecimal before it names a partition."""
        reads = _WALK_READS.of(table)
        rows = await ch.query_all(reads.partition_ids, params=self._of(org, namespace, model))
        partitions = {str(r["partition_id"]): str(r["scope"]) for r in rows}
        staging.checked_ids(table, partitions)
        return partitions

    async def partition_ids(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        table: str,
        ch: _CHClient | None = None,
    ) -> list[str]:
        """The ids of the scope's partitions of `model` in `table`, the index table or
        its staging table."""
        return sorted(await self._partitions(org, namespace, model, table, ch or _default_client()))

    async def parts(
        self, org: str, namespace: str, *, model: str, table: str, ch: _CHClient | None = None
    ) -> dict[str, Any]:
        """The index's active parts on the replica that answers: how many (`parts`),
        their rows (`n`), the rescoring estimate (`estimate`), their bytes on disk
        (`disk_bytes`), each part's rows (`part_rows`), and the rows of the scope's
        partition (`partition_rows`), which a search compares its candidates with. The
        partition ids are read under the scope's own predicate and checked to be
        hexadecimal before they name a partition."""
        ch = ch or _default_client()
        partitions = await self._partitions(
            org, namespace, model, MEMORY_INDEX.checked_table(table), ch
        )
        names = ("parts", "n", "estimate", "disk_bytes")
        out: dict[str, Any] = dict.fromkeys(names, 0)
        out["part_rows"] = []
        out["partition_rows"] = {}
        if not partitions:
            return out
        found = await ch.query_all(
            PARTS,
            params={
                "table": MEMORY_INDEX.index_name,
                "ids": sorted(partitions),
                "graph_rows": RESCORED_ROWS_PER_GRAPH,
            },
        )
        for r in found:
            for name in names:
                out[name] += int(r[name] or 0)
            out["part_rows"] += [int(n) for n in r["part_rows"] or ()]
            out["partition_rows"][partitions[str(r["partition_id"])]] = int(r["n"] or 0)
        return out

    async def stored_key(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        table: str,
        ch: _CHClient | None = None,
    ) -> Key | None:
        """The key of one stored vector of the scope in `table`, the index table or its
        staging table; None when it holds none."""
        params = self._of(org, namespace, model)
        return await index_store.first_key(_WALK_READS.of(table).sample_one, params, _key, ch)

    async def staging_sample(
        self, org: str, namespace: str, *, model: str, vectors: int, ch: _CHClient | None = None
    ) -> list[Key]:
        """The keys of up to `vectors` stored vectors of the staging table, each once,
        spread by the hash of the key: both legs in proportion, and at least
        `SAMPLE_PER_LEG` of each the table holds."""
        params = {**self._of(org, namespace, model), "n": vectors}
        return await index_store.keys(SAMPLE_STAGING, params, _key, ch)

    async def staging_held_keys(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        keys: Sequence[Key],
        ch: _CHClient | None = None,
    ) -> int:
        """How many of `keys` the staging table holds."""
        params = {**self._of(org, namespace, model), "keys": list(keys)}
        return await index_store.held_keys(HELD_KEYS_STAGING, params, ch)

    def _stored(self, org: str, namespace: str, model: str, of: Key) -> dict[str, Any]:
        """The parameters of a read of the stored vector of the key `of`."""
        scope, agent, user_id, session_id, memory_key, version, leg = of
        return {
            **self._of(org, namespace, model),
            "of_scope": scope,
            "of_agent": agent,
            "of_user": user_id,
            "of_session": session_id,
            "of_key": memory_key,
            "of_v": version,
            "of_leg": leg,
        }

    async def warm(
        self,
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
        """Load the scope's graphs in the index table `table` on every replica with a
        candidate read of the stored vector of the key `of`; each replica that returned
        candidates, with its clock's time then. A replica that does not answer is left
        out (`skip_unavailable_shards`). The read has `seconds`."""
        MEMORY_INDEX.checked_table(table)
        return await index_store.warm(
            WARM_EACH,
            {**self._stored(org, namespace, model, of), "c": count},
            count=count,
            candidate_list=candidate_list,
            seconds=seconds,
            ch=ch,
        )

    async def staging_load_probe(
        self,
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
        """Load the graphs of the scope's staging partitions with a candidate read of
        the stored vector of the key `of`; the replica that ran it. The read has
        `seconds`."""
        rows = await index_store.graph_read(
            LOAD_PROBE_STAGING,
            {**self._stored(org, namespace, model, of), "c": count},
            count=count,
            candidate_list=candidate_list,
            seconds=seconds,
            ch=ch,
        )
        return str(rows[0]["replica"]) if rows else ""

    async def staging_nearest_keys(
        self,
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
        """The nearest `keys` rows of the leg of `of` among the `count` candidates of
        its stored vector in the staging table, without the rows of its own key."""
        rows = await index_store.graph_read(
            NEAREST_KEYS_STAGING,
            {**self._stored(org, namespace, model, of), "c": count, "k": keys},
            count=count,
            candidate_list=candidate_list,
            seconds=seconds,
            ch=ch,
        )
        return index_store.distances(rows, _key)

    async def staging_exact_neighbours(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        dim: int,
        of: Key,
        count: int,
        ch: _CHClient | None = None,
    ) -> dict[Key, float]:
        """The keys of the `count` servable heads the staging table holds a row of the
        leg of `of` for, nearest to its stored vector of `of` by the exact scan of that
        leg's vectors in the scope, without its own key."""
        params = {**self._stored(org, namespace, model, of), "dim": dim, "k": count}
        return await index_store.exact_read(EXACT_NEIGHBOURS_STAGING[of[6]], params, _key, ch)


async def indexed(*, ch: _CHClient | None = None) -> list[tuple[str, str, str, bool]]:
    """Each (index table, org, namespace) where the index table holds a row of the
    namespace, and whether a `method` row of any build unit names it: a method written
    before the read keeps its namespace's partitions. The memory index has one graph
    table."""
    return await index_store.indexed(INDEXED_NAMED, _INDEX, ch)


# --- A search's reads ---


async def candidates(
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The memory keys of the scope's `count` index rows nearest to `vector`, nearest
    first, each with its exact distance and its rows among them (`n`): a search's read
    through the scope's graph (`index_store.graph_read`)."""
    return await index_store.graph_read(
        CANDIDATES,
        _nearest_params(org, namespace, model, scope, vector, count),
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )


async def leg_rows(
    org: str,
    namespace: str,
    *,
    model: str,
    scope: str,
    vector: Sequence[float],
    count: int,
    candidate_list: int,
    seconds: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The scope's `count` index rows nearest to `vector` themselves, nearest first, each
    with its leg and its exact distance (`LEG_ROWS`): a write's conflict read through the
    scope's graph, as a search reads it."""
    return await index_store.graph_read(
        LEG_ROWS,
        _nearest_params(org, namespace, model, scope, vector, count),
        count=count,
        candidate_list=candidate_list,
        seconds=seconds,
        ch=ch,
    )


def _nearest_params(
    org: str, namespace: str, model: str, scope: str, vector: Sequence[float], count: int
) -> dict[str, Any]:
    """The parameters of a read of the scope's `count` index rows nearest to `vector`."""
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "scope": scope,
        "q": list(vector),
        "c": count,
    }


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
    """The value rows of the scope's partition of the index table that every one of
    `terms` keeps, with the `params` they name: every value row with no term
    (`_scope_rows`)."""
    bound = {**(params or {}), "org": org, "ns": namespace, "model": model, "scope": scope}
    return await index_store.count(_scope_rows(terms), bound, ch)


async def kept_count(
    org: str,
    namespace: str,
    *,
    scope: str,
    model: str,
    terms: Sequence[str],
    params: Mapping[str, Any],
    ch: _Reads | None = None,
) -> int:
    """How many servable heads of `model` the namespace's scope holds that every one of a
    search's narrowing `terms` keeps, with the `params` they name: identity in
    `PREWHERE`, row state and `terms` on each key's head, which FINAL keeps here and the
    fact statement's head test there (`fact_sql.head_test_sql`). The primary key still
    narrows the read to a sort-key term among them (the agent, the user, the session),
    which every version of a key shares. The counted namespace is bound as `counted_ns`:
    `ns` stays the request's, which a term over the tables beside the rows names (a
    category filter), so a count of a shadow's heads keeps what the fact statement keeps.
    It fails past `FILTER_COUNT_SECONDS` (`FILTER_COUNT_SETTINGS`): the sort key leads
    with those columns, so a count stopped part way would hold the rows of the agents and
    users that sort first."""
    where = " AND ".join([SERVABLE, "embedding_dim > 0", *terms])
    sql = (
        "SELECT count() AS n FROM loom.memory_embeddings AS e FINAL "
        "PREWHERE e.org = {org:String} AND e.namespace = {counted_ns:String} "
        f"AND e.scope = {{scope:String}} WHERE {where} "
        f"{index_store.settings_clause(FILTER_COUNT_SETTINGS)}"
    )
    bound = {**params, "org": org, "counted_ns": namespace, "scope": scope, "model": model}
    return await index_store.count(sql, bound, ch)


async def graph_rows(
    org: str, namespace: str, *, scope: str, model: str, dim: int, ch: _CHClient | None = None
) -> int:
    """The rows the scope's graph of `model` at `dim` holds once built (`GRAPH_ROWS`)."""
    params = {"org": org, "ns": namespace, "scope": scope, "model": model, "dim": dim}
    return await index_store.source_count(GRAPH_ROWS, params, ch)

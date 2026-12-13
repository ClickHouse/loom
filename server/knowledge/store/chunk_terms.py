"""The statements on `loom.chunk_terms`, the postings of loom.chunks, outside an
erasure. The view `loom.chunk_terms_mv` writes the rows inside each chunk insert; this
module removes them when a write removes its own chunks, and holds what the worker
`knowledge_chunk_terms` sends: the read of every namespace's chunks and state, the
sweep's reads and its fill, the read of the versions whose chunks are gone, and the
`terms` row of `loom.chunk_vector_state`, which that worker alone writes. It also holds
what a report of the postings reads (`knowledge.inspect`, `loom lexical-postings-status`)
and the `terms_reset` row, which `loom lexical-postings-reset` alone writes."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.core import rmt_carry
from server.core.ch import (
    class_timeout_s,
    late_send,
    own_write_reads,
    start_guard,
    statement_timeout,
)
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.state import STATE_WRITE_SETTINGS, age_ms_sql, write_layered_sql
from server.knowledge.domain.chunk_terms import (
    CHECKED_AT,
    CHUNK_ROWS,
    COMPLETE,
    FILL_SECONDS,
    FILLING,
    NOT_ACCESS_LIST_SQL,
    PHASE_RESET,
    TERM_ROWS,
    TERMS,
    TERMS_RESET,
    TERMS_TIMES,
    UNCHECKED,
    VERSION_ID_SQL,
    VIEW_FILTER_SQL,
    Cursor,
    TermsState,
    terms_state,
    version_id_sql,
    view_select_sql,
)
from server.knowledge.domain.live_chunks import live_chunk_sql

log = logging.getLogger(__name__)

# The ids of the versions bound as `{rows:Array(Tuple(String, UInt64))}` in the namespace
# bound as `{ns:String}`. A table-less read computes them and the deletes bind its
# answer: the oldest release Loom runs on takes no array computed inside a delete as the
# set of an `IN`.
_VERSION_IDS = (
    f"arrayMap(r -> {version_id_sql('{ns:String}', 'r.1', 'r.2')}, "
    "{rows:Array(Tuple(String, UInt64))})"
)


# The rows of the versions bound as `{ids:Array(UInt64)}`: their term rows, and every row.
_NAMESPACE = "org = {org:String} AND namespace = {ns:String}"
_OF_VERSIONS = "version_id IN {ids:Array(UInt64)}"
_TERM_ROWS_OF_VERSIONS = f"{_NAMESPACE} AND {TERM_ROWS} AND {_OF_VERSIONS}"
_ROWS_OF_VERSIONS = f"{_NAMESPACE} AND {_OF_VERSIONS}"


async def delete_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the postings of these (source, version) pairs, after their chunks: the
    term rows, then every row left once a count finds no term row of the versions. A
    term row carries no writer, so the chunk row is what an erasure of the writer and its
    census find a chunk's words by, and it stays while one of them is stored. The second
    delete names both kinds of row: a chunk of the versions written after the count has
    its term rows in no earlier delete. The term rows' delete is waited for on every
    replica, since the count reads it back; the second is not: no caller reads it back."""
    if not versions:
        return
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT {_VERSION_IDS} AS ids",
        params={"ns": namespace, "rows": [(u, int(v)) for u, v in versions]},
    )
    await delete_version_ids(org, namespace, [int(i) for i in row["ids"]] if row else [], ch=ch)


async def delete_version_ids(
    org: str, namespace: str, ids: Sequence[int], *, ch: _CHClient | None = None
) -> bool:
    """Delete the postings of the versions these ids name, as `delete_versions` does:
    the term rows, a count of the term rows left, and every row once none is. False
    when term rows stayed, so their chunk rows did."""
    ch = ch or _default_client()
    params = {"org": org, "ns": namespace, "ids": [int(i) for i in ids]}
    await ch.execute(
        f"DELETE FROM loom.chunk_terms WHERE {_TERM_ROWS_OF_VERSIONS} "
        "SETTINGS lightweight_deletes_sync = 2",
        params=params,
    )
    # The sort key orders a namespace's rows by term, so the count reads every term range
    # of the namespace: it takes the DDL class's deadline, as the delete it reads back
    # does, where the read deadline would stop the caller on a large namespace. With
    # `ch_timeout_ddl_s` 0 the scope sets nothing and the read deadline stands.
    with statement_timeout(class_timeout_s("ddl")):
        left = await ch.query_one(
            f"SELECT count() AS term_rows FROM loom.chunk_terms WHERE {_TERM_ROWS_OF_VERSIONS}",
            params=params,
        )
    if left and int(left["term_rows"]):
        log.warning(
            "knowledge: %d term rows of loom.chunk_terms are stored after their delete; "
            "their chunk rows stay for an erasure to find them",
            int(left["term_rows"]),
        )
        return False
    await ch.execute(
        f"DELETE FROM loom.chunk_terms WHERE {_ROWS_OF_VERSIONS} "
        "SETTINGS lightweight_deletes_sync = 0",
        params=params,
    )
    return True


# --- The worker `knowledge_chunk_terms` ---

_OF_MODEL = f"{_NAMESPACE} AND embedding_model = {{model:String}}"
# A sweep walks a namespace's chunks of one model along this key. The bound on the
# address alone is what the primary key takes; the pair cuts inside one address.
_KEY = "(source_uri, chunk_idx)"
_AFTER = (
    f"source_uri >= {{after_uri:String}} AND {_KEY} > ({{after_uri:String}}, {{after_idx:UInt32}})"
)
_UPTO = (
    f"source_uri <= {{upto_uri:String}} AND {_KEY} <= ({{upto_uri:String}}, {{upto_idx:UInt32}})"
)
# The start of a sweep: no chunk has an empty address.
START: Cursor = ("", 0)
# Where a batch that starts after a key ends: the key of the last of the next `n` chunk
# rows, and how many there were. It reads the key columns alone, in key order.
BATCH_END = (
    f"SELECT max({_KEY}) AS upto, count() AS n FROM (SELECT source_uri, chunk_idx "
    f"FROM loom.chunks WHERE {_OF_MODEL} AND {_AFTER} "
    "ORDER BY org, namespace, embedding_model, source_uri, chunk_idx LIMIT {n:UInt32})"
)
# The chunks of a batch that lack postings: those the view would write, retired versions
# included, whose chunk row is not stored. The set they are compared with holds the
# stored chunk rows of the batch's versions alone. The chunks' key reads those versions
# as one range, and the postings' key reads the granules their ids lie in, so the set
# does not grow with the namespace, and the read stops growing once the namespace's
# chunk rows fill more granules than a batch has versions.
_LACKING = (
    f"{_OF_MODEL} AND {_AFTER} AND {_UPTO} AND ({VERSION_ID_SQL}, chunk_idx) NOT IN ("
    f"SELECT version_id, chunk_idx FROM loom.chunk_terms WHERE {_NAMESPACE} AND {CHUNK_ROWS} "
    f"AND version_id IN (SELECT {VERSION_ID_SQL} FROM loom.chunks "
    f"WHERE {_OF_MODEL} AND {_AFTER} AND {_UPTO}))"
)
MISSING = f"SELECT count() AS n FROM loom.chunks WHERE {VIEW_FILTER_SQL} AND {_LACKING}"
# The fill: the postings of those chunks, by the view's own select, inside ClickHouse.
# It refuses to start after `start_by` (ClickHouse's clock, epoch milliseconds), so a
# statement the client sends again after a network error, or one held behind others,
# reads no chunk later than the wait of an erasure allows for.
FILL = (
    "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, term_count, "
    "doc_len, shared, source_uri, doc_version, user_id) "
    + view_select_sql(f"{start_guard('{start_by:Int64}')} AND {_LACKING}")
)
# The fill is stopped at its limit, in ClickHouse and in this process. Each call carries
# its own deduplication token (CHClient.execute), so a statement sent again after a
# network error lands once and a namespace filled again after a reset is not dropped
# as a copy of its first fill.
FILL_SETTINGS: dict[str, Any] = {"max_execution_time": FILL_SECONDS}
# The version ids of a namespace's chunk rows that no chunk the view would write holds:
# the first `n` in id order, or those among the ids bound as `ids`.
ORPHANS = (
    f"SELECT DISTINCT version_id FROM loom.chunk_terms WHERE {_NAMESPACE} AND {CHUNK_ROWS}<ids> "
    f"AND version_id NOT IN (SELECT {VERSION_ID_SQL} FROM loom.chunks "
    f"WHERE {_OF_MODEL} AND {VIEW_FILTER_SQL}) ORDER BY version_id LIMIT {{n:UInt32}}"
)
ORPHANS_FIRST = ORPHANS.replace("<ids>", "")
ORPHANS_AMONG = ORPHANS.replace("<ids>", f" AND {_OF_VERSIONS}")
READ_SETTINGS: dict[str, Any] = {"max_execution_time": FILL_SECONDS}
# Unfinished mutations of the postings table: an erasure's delete, or one of the worker's.
UNFINISHED = (
    "SELECT count() AS n FROM system.mutations "
    "WHERE database = currentDatabase() AND table = 'chunk_terms' AND is_done = 0"
)
# Active parts of loom.chunks that hold rows and no stored `doc_len`, and the table's
# unfinished mutations.
LENGTH_PARTS = (
    "SELECT (SELECT count() FROM system.parts WHERE database = currentDatabase() "
    "AND table = 'chunks' AND active AND rows > 0 AND name NOT IN ("
    "SELECT name FROM system.parts_columns WHERE database = currentDatabase() "
    "AND table = 'chunks' AND active AND column = 'doc_len')) AS lacking, "
    "(SELECT count() FROM system.mutations WHERE database = currentDatabase() "
    "AND table = 'chunks' AND is_done = 0) AS mutating"
)
MATERIALIZE_LENGTH = (
    "ALTER TABLE loom.chunks MATERIALIZE COLUMN doc_len SETTINGS mutations_sync = 0"
)


# One row per namespace that holds a chunk of the model the view would write, or a row
# of either slot: its chunks, the newest row of each slot, and every age by ClickHouse's
# own clock. The namespaces with no `terms` row come first, then those still filling,
# then the complete ones, the largest first in each: the side of the join a namespace
# lacks reads as empty, not NULL, whatever the server's profile says, since NULL would
# sort those namespaces last.
_STATES = (
    "SELECT org, namespace, chunks, terms, terms_detail, terms_age_ms, reset, "
    + ", ".join(f"{key}_age_ms" for key in TERMS_TIMES)
    + " FROM (SELECT org, toString(namespace) AS namespace, count() AS chunks FROM loom.chunks "
    f"WHERE embedding_model = {{model:String}} AND {VIEW_FILTER_SQL}<of> "
    "GROUP BY org, namespace) AS held FULL JOIN (SELECT org, namespace, "
    f"anyIf(value, slot = '{TERMS}') AS terms, anyIf(detail, slot = '{TERMS}') AS terms_detail, "
    f"anyIf(age_ms, slot = '{TERMS}') AS terms_age_ms, "
    f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{TERMS_RESET}') AS reset, "
    + ", ".join(
        f"anyIf({age_ms_sql(key)}, slot = '{TERMS}') AS {key}_age_ms" for key in TERMS_TIMES
    )
    + " FROM (SELECT org, namespace, slot, value, detail, written_at, "
    "dateDiff('millisecond', written_at, now64(3)) AS age_ms "
    f"FROM loom.chunk_vector_state FINAL WHERE slot IN ('{TERMS}', '{TERMS_RESET}')<of>) "
    "GROUP BY org, namespace) AS state USING (org, namespace) "
    f"ORDER BY terms != '', terms = '{COMPLETE}', chunks DESC, org, namespace "
    "SETTINGS join_use_nulls = 0"
)
STATES = _STATES.replace("<of>", "")
STATE = _STATES.replace("<of>", f" AND {_NAMESPACE}")
# The namespace's `terms` row, newer than the one it holds, in the layers every state
# row with times is written in: the start of a fill statement is the clock of the
# replica that runs the insert.
WRITE_TERMS = write_layered_sql("loom.chunk_vector_state", TERMS)


async def states(*, model: str, ch: _CHClient | None = None) -> list[TermsState]:
    """Every namespace of the deployment that holds a chunk of `model` the view would
    write or a row of either slot: those with no `terms` row first, then those still
    filling, then the complete ones, the largest first in each. It reads the filter's
    columns of every chunk row, so it takes the limit of the sweep's reads and not the
    read deadline."""
    with own_write_reads(), statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            STATES, params={"model": model}, settings=READ_SETTINGS
        )
    return [terms_state(row) for row in rows]


async def state(org: str, namespace: str, *, model: str, ch: _CHClient | None = None) -> TermsState:
    """One namespace as `states` reads it; every value empty when it holds neither."""
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(
            STATE, params={"org": org, "ns": namespace, "model": model}
        )
    return terms_state(rows[0] if rows else {"org": org, "namespace": namespace})


async def write_terms(
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `terms` row, newer than the one it holds: `detail`, over the
    times of the held row named in `keep`, with ClickHouse's clock under each key of
    `stamp`."""
    await (ch or _default_client()).execute(
        WRITE_TERMS,
        params={
            "org": org,
            "ns": namespace,
            "value": value,
            "detail": detail,
            "keep": list(keep),
            "stamp": list(stamp),
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


def _range(org: str, namespace: str, model: str, after: Cursor, upto: Cursor) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "model": model,
        "after_uri": after[0],
        "after_idx": after[1],
        "upto_uri": upto[0],
        "upto_idx": upto[1],
    }


async def batch_end(
    org: str,
    namespace: str,
    *,
    model: str,
    after: Cursor,
    rows: int,
    ch: _CHClient | None = None,
) -> tuple[Cursor, int]:
    """The key a batch of `rows` chunk rows after `after` ends at, and how many rows it
    holds: fewer than `rows` at the namespace's end, 0 when no chunk follows `after`."""
    row = await (ch or _default_client()).query_one(
        BATCH_END,
        {"org": org, "ns": namespace, "model": model}
        | {"after_uri": after[0], "after_idx": after[1], "n": rows},
    )
    n = int((row or {}).get("n") or 0)
    if not row or not n:
        return after, 0
    uri, idx = row["upto"]
    return (str(uri), int(idx)), n


async def missing(
    org: str,
    namespace: str,
    *,
    model: str,
    after: Cursor,
    upto: Cursor,
    ch: _CHClient | None = None,
) -> int:
    """The chunks of the batch the view would write that hold no posting."""
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            MISSING, _range(org, namespace, model, after, upto), settings=READ_SETTINGS
        )
    return int(rows[0]["n"]) if rows else 0


async def clock_ms(*, ch: _CHClient | None = None) -> int:
    """ClickHouse's clock in epoch milliseconds, as it was no later than this answer."""
    server_s, _measured = await rmt_carry.measure_send_clock(ch or _default_client())
    return round(server_s * 1000)


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    after: Cursor,
    upto: Cursor,
    start_by_ms: int,
    ch: _CHClient | None = None,
) -> None:
    """Write the postings of those chunks, inside ClickHouse: no text passes through
    the process. Run again, it writes nothing. A statement that reaches ClickHouse after
    `start_by_ms` on its clock writes nothing and raises `LateSendError`: every attempt
    the client makes carries the same deadline."""
    params = _range(org, namespace, model, after, upto) | {"start_by": int(start_by_ms)}
    try:
        with statement_timeout(FILL_SECONDS):
            await (ch or _default_client()).execute(FILL, params=params, settings=FILL_SETTINGS)
    except Exception as e:
        late = late_send(e, "a postings fill")
        if late is not None:
            raise late from None  # the next pass records a new start and fills the batch
        raise


async def orphans(
    org: str,
    namespace: str,
    *,
    model: str,
    limit: int,
    among: Sequence[int] | None = None,
    ch: _CHClient | None = None,
) -> list[int]:
    """The version ids of the namespace's chunk rows whose chunks are gone: the first
    `limit` in id order, or those of `among`."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "model": model, "n": limit}
    if among is not None and not among:
        return []
    with statement_timeout(FILL_SECONDS):
        rows = await (ch or _default_client()).query_all(
            ORPHANS_FIRST if among is None else ORPHANS_AMONG,
            params=params if among is None else {**params, "ids": [int(i) for i in among]},
            settings=READ_SETTINGS,
        )
    return [int(r["version_id"]) for r in rows]


async def unfinished_mutations(*, ch: _CHClient | None = None) -> int:
    """How many mutations of `loom.chunk_terms` are unfinished on the replica that
    answers."""
    row = await (ch or _default_client()).query_one(UNFINISHED)
    return int((row or {}).get("n") or 0)


async def materialize_length(*, ch: _CHClient | None = None) -> bool:
    """Ask ClickHouse to store `doc_len` in the parts of loom.chunks written before the
    column, when an active part lacks it and the table has no unfinished mutation. The
    statement is not waited for. Whether it was sent."""
    client = ch or _default_client()
    row = await client.query_one(LENGTH_PARTS)
    if not row or not int(row["lacking"]) or int(row["mutating"]):
        return False
    await client.execute(MATERIALIZE_LENGTH)
    return True


# --- What a report reads, and the reset an operator asks for ---

# The versions of the scope retired under the model: no search reads their chunks.
_RETIRED = (
    "SELECT version_id FROM loom.chunk_supersessions "
    "WHERE org = {org:String}<of> AND embedding_model = {model:String}"
)
# A reset whose delete of the postings is still to come: one newer than the reset the
# `terms` row names, or the one that row waits to delete for.
_RESET_PENDING = (
    "reset != 0 AND (reset != JSONExtractUInt(terms_detail, 'reset') "
    f"OR (terms = '{FILLING}' AND JSONExtractString(terms_detail, 'phase') = '{PHASE_RESET}'))"
)
# The namespaces of the org that hold a chunk of the model: the scope of the liveness
# predicate of a read of the whole org.
_ORG_NAMESPACES = (
    "WITH (SELECT groupUniqArray(toString(namespace)) FROM loom.chunks "
    "WHERE org = {org:String} AND embedding_model = {model:String}) AS namespace_set "
)
# One row per namespace of the org that holds a chunk a search ranks, a chunk row or a
# row of either slot, the largest first. `rankable_chunks` are the live chunks of the
# model that carry a vector, and `chunk_rows` the chunks whose chunk row is stored, of
# versions that are not retired, each counted once: a row a second fill wrote is one
# after a merge. Neither count reads chunk text. The time and counts of the last check
# are read from the `terms` row's `detail` as the worker wrote them, and the time only
# from a row that holds the counts: the row of a sweep under way or of a reset keeps the
# time and not the counts. `<of>` narrows every read to one namespace, `<live>` is the
# liveness predicate of that scope and `<with>` names the namespaces it reads.
_POSTINGS = (
    f"SELECT namespace, if(terms IN ('{FILLING}', '{COMPLETE}'), terms, '{UNCHECKED}') AS state, "
    "chunk_rows, rankable_chunks, if(JSONHas(terms_detail, 'checked'), "
    f"parseDateTime64BestEffortOrNull(JSONExtractString(terms_detail, '{CHECKED_AT}'), 3, 'UTC'), "
    "NULL) AS checked_at, "
    "JSONExtractUInt(terms_detail, 'checked', 'missing') AS filled_by_last_check, "
    "JSONExtractUInt(terms_detail, 'checked', 'suspects') AS orphans_found_by_last_check, "
    f"if({_RESET_PENDING}, fromUnixTimestamp64Milli(reset, 'UTC'), NULL) AS reset_requested_at "
    "FROM (SELECT namespace, rankable_chunks, chunk_rows FROM ("
    "<with>SELECT toString(namespace) AS namespace, count() AS rankable_chunks FROM loom.chunks "
    "WHERE org = {org:String}<of> AND embedding_model = {model:String} AND embedding_dim > 0 "
    f"AND <live> AND {NOT_ACCESS_LIST_SQL} GROUP BY namespace) AS held FULL JOIN ("
    "SELECT toString(namespace) AS namespace, uniqExact(version_id, chunk_idx) AS chunk_rows "
    f"FROM loom.chunk_terms WHERE org = {{org:String}}<of> AND {CHUNK_ROWS} "
    f"AND version_id NOT IN ({_RETIRED}) GROUP BY namespace) AS stored USING (namespace)"
    ") AS counted FULL JOIN (SELECT namespace, "
    f"anyIf(value, slot = '{TERMS}') AS terms, anyIf(detail, slot = '{TERMS}') AS terms_detail, "
    f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{TERMS_RESET}') AS reset "
    "FROM loom.chunk_vector_state FINAL WHERE org = {org:String}<of> "
    f"AND slot IN ('{TERMS}', '{TERMS_RESET}') GROUP BY namespace) AS state USING (namespace) "
    "ORDER BY rankable_chunks DESC, namespace SETTINGS join_use_nulls = 0"
)
POSTINGS = (
    _POSTINGS.replace("<of>", " AND namespace = {ns:String}")
    .replace("<live>", live_chunk_sql(namespace="ns", model="model"))
    .replace("<with>", "")
)
ORG_POSTINGS = (
    _POSTINGS.replace("<of>", "")
    .replace("<live>", live_chunk_sql(namespace_set="namespace_set", model="model"))
    .replace("<with>", _ORG_NAMESPACES)
)
# The namespace's `terms_reset` row, newer than the one it holds: the worker answers a
# reset whose version differs from the one its `terms` row names.
WRITE_TERMS_RESET = write_layered_sql("loom.chunk_vector_state", TERMS_RESET)


async def postings(
    org: str, namespace: str | None, *, model: str, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """What a report says of the postings of one namespace, or of every namespace of
    the org for None, the largest first: its state (`filling`, `complete`, or `none`
    with no `terms` row), the chunks a search of `model` ranks, the chunks whose postings
    are stored, the last check's time and counts, and the time of a reset whose delete is
    still to come. No row for a namespace that holds none of them. The read of a whole
    org takes the limit of the sweep's reads."""
    client = ch or _default_client()
    params = {"org": org, "model": model}
    if namespace is not None:
        return await client.query_all(POSTINGS, params=params | {"ns": namespace})
    with statement_timeout(FILL_SECONDS):
        return await client.query_all(ORG_POSTINGS, params=params, settings=READ_SETTINGS)


async def request_terms_reset(
    org: str, namespace: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for the namespace's postings to be deleted and written again: one
    `terms_reset` row, newer than the one the namespace holds. It deletes nothing; the
    worker reads the row at its next pass."""
    await (ch or _default_client()).execute(
        WRITE_TERMS_RESET,
        params={
            "org": org,
            "ns": namespace,
            "value": "",
            "detail": "{}",
            "keep": [],
            "stamp": [],
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )

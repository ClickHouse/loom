"""The statements on `loom.chunk_terms`, the postings of loom.chunks, outside an
erasure. The view `loom.chunk_terms_mv` writes the rows inside each chunk insert; this
module removes them when a write removes its own chunks, and holds what the worker
`knowledge_chunk_terms` sends: the read of every namespace's chunks and state, the
sweep's reads and its fill, the read of the versions whose chunks are gone, and the
`terms` row of `loom.chunk_vector_state`, which that worker alone writes."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.core.ch import class_timeout_s, own_write_reads, statement_timeout
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.state import NEXT_VERSION, STATE_WRITE_SETTINGS
from server.knowledge.domain.chunk_terms import (
    CHUNK_ROWS,
    FILL_SECONDS,
    TERM_ROWS,
    TERMS,
    TERMS_RESET,
    TERMS_TIMES,
    VERSION_ID_SQL,
    VIEW_FILTER_SQL,
    Cursor,
    TermsState,
    terms_state,
    version_id_sql,
    view_select_sql,
)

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
# included, whose chunk row is not stored. The chunk rows of a namespace are one range
# of the postings' key.
_LACKING = (
    f"{_OF_MODEL} AND {_AFTER} AND {_UPTO} AND ({VERSION_ID_SQL}, chunk_idx) NOT IN ("
    f"SELECT version_id, chunk_idx FROM loom.chunk_terms WHERE {_NAMESPACE} AND {CHUNK_ROWS})"
)
MISSING = f"SELECT count() AS n FROM loom.chunks WHERE {VIEW_FILTER_SQL} AND {_LACKING}"
# The fill: the postings of those chunks, by the view's own select, inside ClickHouse.
FILL = (
    "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, term_count, "
    f"doc_len, shared, source_uri, doc_version, user_id) {view_select_sql(_LACKING)}"
)
# The fill is stopped at its limit, in ClickHouse and in this process. Its blocks are
# not deduplicated: a namespace filled again after a reset writes the blocks it wrote
# before, which a table that deduplicates the blocks of an `INSERT … SELECT` would drop.
FILL_SETTINGS: dict[str, Any] = {"max_execution_time": FILL_SECONDS, "insert_deduplicate": 0}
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


def _age_ms(key: str) -> str:
    """Milliseconds since the time a `terms` row's `detail` holds under `key`."""
    return (
        "dateDiff('millisecond', parseDateTime64BestEffortOrNull("
        f"JSONExtractString(detail, '{key}'), 3, 'UTC'), now64(3, 'UTC'))"
    )


# One row per namespace that holds a chunk of the model the view would write, or a row
# of either slot: its chunks, the newest row of each slot, and every age by ClickHouse's
# own clock. The namespaces with no `terms` row come first, then the largest: the side
# of the join a namespace lacks reads as empty, not NULL, whatever the server's profile
# says, since NULL would sort those namespaces last.
_STATES = (
    "SELECT org, namespace, chunks, terms, terms_detail, terms_age_ms, reset, "
    + ", ".join(f"{key}_age_ms" for key in TERMS_TIMES)
    + " FROM (SELECT org, toString(namespace) AS namespace, count() AS chunks FROM loom.chunks "
    f"WHERE embedding_model = {{model:String}} AND {VIEW_FILTER_SQL}<of> "
    "GROUP BY org, namespace) AS held FULL JOIN (SELECT org, namespace, "
    f"anyIf(value, slot = '{TERMS}') AS terms, anyIf(detail, slot = '{TERMS}') AS terms_detail, "
    f"anyIf(age_ms, slot = '{TERMS}') AS terms_age_ms, "
    f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{TERMS_RESET}') AS reset, "
    + ", ".join(f"anyIf({_age_ms(key)}, slot = '{TERMS}') AS {key}_age_ms" for key in TERMS_TIMES)
    + " FROM (SELECT org, namespace, slot, value, detail, written_at, "
    "dateDiff('millisecond', written_at, now64(3)) AS age_ms "
    f"FROM loom.chunk_vector_state FINAL WHERE slot IN ('{TERMS}', '{TERMS_RESET}')<of>) "
    "GROUP BY org, namespace) AS state USING (org, namespace) "
    "ORDER BY terms != '', chunks DESC, org, namespace SETTINGS join_use_nulls = 0"
)
STATES = _STATES.replace("<of>", "")
STATE = _STATES.replace("<of>", f" AND {_NAMESPACE}")
# The namespace's `terms` row, newer than the one it holds. Its `detail` is three
# layers, the later over the earlier: the times named in `keep` as the row it replaces
# holds them, the writer's `detail`, and ClickHouse's own clock under each key of
# `stamp`. So the start of a fill statement is the time of the replica that runs the
# insert: the statement reads the held row itself, with sequential consistency.
WRITE_TERMS = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, detail, actor, written_at) "
    f"SELECT {{org:String}}, {{ns:String}}, '{TERMS}', {{value:String}}, "
    "JSONMergePatch(toJSONString(mapFilter((k, v) -> v != '', mapFromArrays("
    "{keep:Array(String)}, arrayMap(k -> JSONExtractString(held, k), "
    "{keep:Array(String)})))), "
    "{detail:String}, toJSONString(mapFromArrays({stamp:Array(String)}, "
    "arrayMap(k -> toString(now64(3, 'UTC')), {stamp:Array(String)})))), "
    f"{{actor:String}}, {NEXT_VERSION} "
    "FROM (SELECT max(written_at) AS newest, argMax(detail, written_at) AS held "
    "FROM loom.chunk_vector_state FINAL "
    f"WHERE {_NAMESPACE} AND slot = '{TERMS}')"
)


async def states(*, model: str, ch: _CHClient | None = None) -> list[TermsState]:
    """Every namespace of the deployment that holds a chunk of `model` the view would
    write or a row of either slot, those with no `terms` row first, then the largest."""
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(STATES, params={"model": model})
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


async def fill(
    org: str,
    namespace: str,
    *,
    model: str,
    after: Cursor,
    upto: Cursor,
    ch: _CHClient | None = None,
) -> None:
    """Write the postings of those chunks, inside ClickHouse: no text passes through
    the process. Run again, it writes nothing."""
    with statement_timeout(FILL_SECONDS):
        await (ch or _default_client()).execute(
            FILL, params=_range(org, namespace, model, after, upto), settings=FILL_SETTINGS
        )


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

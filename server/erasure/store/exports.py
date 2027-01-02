"""The reads behind `erasure.export`: a subject's rows per section, a page at a time.

Each section reads in the order of its `Key` from the position after the last row of the
page before, `Shown` applied before the bound, so a hidden row never takes a visible
row's place. A ClickHouse read asks one row past the page `WITH TIES`: `page_cut` serves
whole tie groups and the extra row says another page follows.

Each key is its table's sort key after `org`, `request_id` closing the ledger's and the
audit log's, so a page starts at its position in the primary index and reads in that
order up to its LIMIT: a walk reads each row about once. A `user_id` scope is a key range
of no table: its pages filter the org's rows in key order, each from its position.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Any, cast

from server.core import pg
from server.core.ch_params import none_of, one_of
from server.core.datetimes import to_naive_utc
from server.core.key_range import after_key_params, after_key_sql, key_from_json
from server.core.naming import (
    FINAL_SKIPS_RESERVED,
    MEMORY_FINAL_SKIPS_RESERVED,
    NOT_RESERVED_PG,
    not_reserved_sql,
)
from server.core.principals import COLLECTION_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.scopes import scope_namespaces
from server.erasure.store.rows import (
    AgentEventExportRow,
    AuditExportRow,
    ChunkExportRow,
    ConversationExportRow,
    ConversationThreadExportRow,
    MemoryExportRow,
    MemoryRecordExportRow,
)
from server.knowledge.domain import turn_liveness, turn_saves
from server.memory.domain.sealed_memory import key_sql, open_row
from server.observability.store.erasure_audit import erasure_rows_shown
from server.observability.store.event_reads import MASKED_EVENTS

# Export-side reads (data subject access request).


@dataclass(frozen=True)
class Shown:
    """The namespaces an export may show its caller, applied in each read before
    its LIMIT so hidden rows never take a visible row's place: none of
    `hidden`, never a mirror, and of the collections only `collections` (None: every
    one)."""

    hidden: tuple[str, ...] = ()
    collections: tuple[str, ...] | None = None

    def clause(self) -> tuple[str, dict[str, Any]]:
        not_hidden, bound = none_of("namespace", self.hidden, "shown_hidden")
        sql = f" AND {not_hidden} AND {not_reserved_sql()}"
        params: dict[str, Any] = dict(bound)
        if self.collections is not None:
            sql += (
                " AND (NOT startsWith(namespace, {shown_prefix:String})"
                " OR namespace IN {shown_collections:Array(String)})"
            )
            params["shown_prefix"] = COLLECTION_PREFIX
            params["shown_collections"] = list(self.collections)
        return sql, params

    def pg_clause(self, first: int) -> tuple[str, list[Any]]:
        """`clause` for a Postgres read: the SQL, its arguments numbered from `$first`. A
        name Postgres cannot store holds no row, so it is left out."""
        hidden = [n for n in self.hidden if not pg.unstorable(n)]
        sql = f" AND NOT (namespace = ANY(${first}::text[])) AND {NOT_RESERVED_PG}"
        args: list[Any] = [hidden]
        if self.collections is not None:
            sql += (
                f" AND (NOT starts_with(namespace, ${first + 1})"
                f" OR namespace = ANY(${first + 2}::text[]))"
            )
            args += [COLLECTION_PREFIX, [n for n in self.collections if not pg.unstorable(n)]]
        return sql, args


_EVERY = Shown()


@dataclass(frozen=True, slots=True)
class Key:
    """A section's sort key: its columns, each with the type it binds as, in read order."""

    columns: tuple[tuple[str, str], ...]

    @property
    def types(self) -> list[str]:
        return [kind for _column, kind in self.columns]

    def order(self) -> str:
        return ", ".join(column for column, _ in self.columns)

    def after(self, values: Sequence[Any] | None) -> tuple[str, dict[str, Any]]:
        """The rows past `values` in this order, column by column (`after_key_sql`), so
        the primary index starts the read at the position; ('', {}) from the first row."""
        if values is None:
            return "", {}
        sql = after_key_sql([column for column, _ in self.columns], self.types)
        return f" AND {sql}", after_key_params(values)

    def of(self, row: Mapping[str, Any]) -> tuple[Any, ...]:
        return tuple(row[column] for column, _ in self.columns)

    def load(self, raw: Sequence[Any]) -> tuple[Any, ...]:
        """A position a cursor carried as JSON (`key_json`), typed as the columns bind."""
        return key_from_json(raw, self.types)


def page_cut(rows: Sequence[Any], limit: int, key: Key) -> tuple[list[Any], tuple[Any, ...] | None]:
    """A page of rows in `key`'s order that hold whole tie groups, as a read that asked
    `limit + 1` rows `WITH TIES` returns them: its rows and the key of the last one when
    another page follows (None on the last page). The rows that tie with the one past the
    page are left to the next page, unless the page's rows all tie with it, a group longer
    than a page, which is served whole."""
    if len(rows) <= limit:
        return list(rows), None
    edge = key.of(rows[limit])
    n = limit
    while n > 0 and key.of(rows[n - 1]) == edge:
        n -= 1
    if n > 0:
        return list(rows[:n]), key.of(rows[n - 1])
    end = limit + 1
    while end < len(rows) and key.of(rows[end]) == edge:
        end += 1
    return list(rows[:end]), edge


MEMORY_KEY = Key(
    (
        ("namespace", "String"),
        ("agent", "String"),
        ("user_id", "String"),
        ("session_id", "String"),
        ("memory_key", "String"),
    )
)
RECORD_KEY = Key(
    (
        ("namespace", "String"),
        ("schema_name", "String"),
        ("memory_key", "String"),
        ("record_id", "UUID"),
    )
)
KNOWLEDGE_KEY = Key(
    (
        ("namespace", "String"),
        ("embedding_model", "String"),
        ("source_uri", "String"),
        ("chunk_idx", "UInt32"),
    )
)
CONVERSATION_KEY = Key(
    (
        ("namespace", "String"),
        ("thread_id", "String"),
        ("ts", "DateTime64(3, 'UTC')"),
        ("msg_id", "String"),
    )
)
THREAD_KEY = Key((("namespace", "String"), ("thread_id", "String")))
# The ledger's and the audit log's sort keys after `org`, then `request_id`: the rows one
# request wrote at one instant tie, and a page serves them together.
LEDGER_KEY = Key(
    (
        ("namespace", "String"),
        ("agent", "String"),
        ("ts", "DateTime64(3)"),
        ("request_id", "String"),
    )
)
AUDIT_KEY = Key(
    (
        ("namespace", "String"),
        ("event_type", "String"),
        ("ts", "DateTime64(3)"),
        ("request_id", "String"),
    )
)


def _scope_clause(scope_type: str, scope_value: str) -> tuple[str, dict[str, Any]]:
    """The scope's WHERE term and its parameters: a user's rows by `user_id`, a namespace
    scope's by each name it holds."""
    if scope_type == "user_id":
        return "user_id = {scope:String}", {"scope": scope_value}
    return one_of("namespace", scope_namespaces(scope_type, scope_value), "scope_names")


def _pg_scope(scope_type: str, scope_value: str) -> tuple[str, Any] | None:
    """`_scope_clause` for a Postgres read: the term with its argument at `$2`, and the
    argument; None when no row can be in scope, every name being one Postgres cannot
    store."""
    if scope_type == "user_id":
        return None if pg.unstorable(scope_value) else ("user_id = $2", scope_value)
    names = [n for n in scope_namespaces(scope_type, scope_value) if not pg.unstorable(n)]
    return ("namespace = ANY($2::text[])", names) if names else None


async def export_memory(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[MemoryExportRow]:
    """Read loom.memory rows for one scope: a user's, a namespace's or a namespace
    list's, in `MEMORY_KEY` order past `after`, with the label columns the audit row of a
    high row names, which the export serves none of. The caller asks one row past its
    page, as `page_cut` reads it."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    tomb_clause = "" if include_tombstoned else " AND tombstoned_at IS NULL"
    after_sql, after_params = MEMORY_KEY.after(after)
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_id,
               memory_key, memory_type,
               value, confidence, source_trace, version, tombstoned_at, created_at,
               expires_at, sensitivity, input_namespaces, label_set_id, reach_removed
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {scope_clause}{tomb_clause}{shown_sql}{after_sql}
        ORDER BY {MEMORY_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={"org": org, "lim": int(limit), **scope_params, **shown_params, **after_params},
        settings=MEMORY_FINAL_SKIPS_RESERVED,
    )
    # memory_id is a UUID column; the export carries it as a string.
    return cast("list[MemoryExportRow]", [{**r, "memory_id": str(r["memory_id"])} for r in rows])


# The export's columns of a head's row JSON that are times, stored as ISO text: a subset
# of `pg_memory.DATETIME_COLS`, which this layer cannot import (pinned in a unit test).
_PG_TIMES = ("tombstoned_at", "created_at", "expires_at")


# The defaults of the fields the export reads that a stored head may leave out: this
# layer cannot import the memory store, so the copy is pinned equal to
# `pg_memory.SPARSE_DEFAULTS` in the tests.
_SPARSE = {"source_trace": "", "sensitivity": ""}


async def export_memory_heads(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
) -> list[MemoryExportRow]:
    """`export_memory` under the Postgres authority: the heads it holds, so a committed
    write ClickHouse has not received yet is in, and a delete it has not received is
    out. A head's key is unique, so the read asks `limit` rows with no ties, in
    `MEMORY_KEY` order past `after`."""
    scope = _pg_scope(scope_type, scope_value)
    if scope is None or pg.unstorable(org):
        return []  # no head holds what Postgres cannot store
    scope_sql, scope_arg = scope
    shown_sql, shown_args = shown.pg_clause(4)
    where = f"org = $1 AND {scope_sql}{shown_sql}"
    if not include_tombstoned:
        where += " AND row->>'tombstoned_at' IS NULL"
    columns = [column for column, _ in MEMORY_KEY.columns]
    after_args: list[Any] = []
    if after is not None:
        first = 4 + len(shown_args)
        marks = ", ".join(f"${first + i}" for i in range(len(columns)))
        where += f" AND ({', '.join(columns)}) > ({marks})"
        after_args = list(after)
    rows = await pg.fetch(
        "SELECT org, namespace, agent, user_id, session_id, memory_id::text AS memory_id, "
        f"memory_key, version, row, {key_sql('c')} AS content_key FROM loom.memory_current c "
        f"WHERE {where} ORDER BY {', '.join(columns)} LIMIT $3",
        org,
        scope_arg,
        int(limit),
        *shown_args,
        *after_args,
    )
    out: list[MemoryExportRow] = []
    for r in rows:
        head = open_row(r["row"], r["content_key"])
        times = {
            col: datetime.fromisoformat(head[col]) if head.get(col) else None for col in _PG_TIMES
        }
        # The keys in `export_memory`'s SELECT order, so the JSON reads the same.
        row = {
            "org": r["org"],
            "namespace": r["namespace"],
            "agent": r["agent"],
            "user_id": r["user_id"],
            "session_id": r["session_id"],
            "memory_id": r["memory_id"],
            "memory_key": r["memory_key"],
            "memory_type": head["memory_type"],
            "value": head["value"],
            "confidence": head["confidence"],
            "source_trace": head.get("source_trace", _SPARSE["source_trace"]),
            "version": r["version"],
            "tombstoned_at": times["tombstoned_at"],
            "created_at": times["created_at"],
            "expires_at": times["expires_at"],
            "sensitivity": head.get("sensitivity", _SPARSE["sensitivity"]),
            "input_namespaces": list(head.get("input_namespaces") or []),
            "label_set_id": int(head.get("label_set_id") or 0),
            "reach_removed": list(head.get("reach_removed") or []),
        }
        out.append(cast("MemoryExportRow", row))
    return out


# The columns of a typed record's export row in ClickHouse `loom.memory_records`.
# `record_id`, `schema_id` and `memory_id` stay UUID columns so WHERE and ORDER BY use the
# primary index (`RECORD_KEY`), and are formatted as strings in Python.
_RECORD_COLUMNS = (
    "org, namespace, schema_id, schema_name, memory_key, memory_id, record_id, "
    "identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, "
    "version, created_at, updated_at, tombstoned_at, source_class, "
    "input_namespaces, label_set_id, reach_removed"
)
# The label fields of a Postgres record head's writer memory row, used when the head was
# written before `published_label` (`pg_records._WRITER_LABEL`).
_PG_RECORD_WRITER_LABEL = (
    "LEFT JOIN LATERAL (SELECT m.row->'input_namespaces' AS input_namespaces, "
    "m.row->'reach_removed' AS reach_removed, "
    "(m.row->>'label_set_id')::numeric AS label_set_id FROM loom.memory_current m "
    "WHERE m.org = r.org AND m.namespace = r.namespace AND m.memory_key = r.memory_key "
    "AND m.agent = r.identity_agent AND m.user_id = r.user_id "
    "AND m.session_id = r.session_id) w ON true"
)


def _format_ch_record(row: Mapping[str, Any]) -> MemoryRecordExportRow:
    return cast(
        "MemoryRecordExportRow",
        {
            **row,
            "schema_id": str(row["schema_id"]),
            "record_id": str(row["record_id"]),
            "memory_id": None if row["memory_id"] is None else str(row["memory_id"]),
            "input_namespaces": list(row.get("input_namespaces") or []),
            "label_set_id": int(row.get("label_set_id") or 0),
            "reach_removed": list(row.get("reach_removed") or []),
        },
    )


def _pg_record_label(row: Mapping[str, Any]) -> dict[str, Any]:
    """Label columns for a Postgres record head: `published_label` when stored, else the
    writer's memory head label from `_PG_RECORD_WRITER_LABEL`."""
    stored = row.get("published_label")
    if stored is not None:
        return {
            "input_namespaces": [
                pg.restore_text(v) for v in (stored.get("input_namespaces") or ())
            ],
            "label_set_id": int(stored.get("label_set_id") or 0),
            "reach_removed": [pg.restore_text(v) for v in (stored.get("reach_removed") or ())],
        }
    return {
        "input_namespaces": [str(v) for v in (row.get("input_namespaces") or ())],
        "label_set_id": int(row.get("label_set_id") or 0),
        "reach_removed": [str(v) for v in (row.get("reach_removed") or ())],
    }


def _format_pg_record(row: Mapping[str, Any]) -> MemoryRecordExportRow:
    """A Postgres `loom.records` head shaped in `export_memory_records`' column order."""
    return cast(
        "MemoryRecordExportRow",
        {
            "org": row["org"],
            "namespace": row["namespace"],
            "schema_id": str(row["schema_id"]),
            "schema_name": row["schema_name"],
            "memory_key": row["memory_key"],
            "memory_id": None if row["memory_id"] is None else str(row["memory_id"]),
            "record_id": str(row["record_id"]),
            "identity_agent": row["identity_agent"],
            "user_id": row["user_id"],
            "session_id": row["session_id"],
            "record_json": row["record_json"],
            "status": "active",
            "valid_at": None if row["valid_at"] is None else to_naive_utc(row["valid_at"]),
            "valid_to": None if row["valid_to"] is None else to_naive_utc(row["valid_to"]),
            "version": int(row["version"]),
            "created_at": to_naive_utc(row["created_at"]),
            "updated_at": to_naive_utc(row["updated_at"]),
            "tombstoned_at": None,
            "source_class": str(row.get("source_class") or ""),
            **_pg_record_label(row),
        },
    )


async def export_memory_records(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[MemoryRecordExportRow]:
    """Read loom.memory_records rows for one scope (decisions included) in `RECORD_KEY`
    order past `after`, with the label columns the audit row of a high row names, which
    the export serves none of."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    tomb_clause = (
        "" if include_tombstoned else " AND tombstoned_at IS NULL AND status != 'tombstoned'"
    )
    after_sql, after_params = RECORD_KEY.after(after)
    rows = await ch.query_all(
        f"""
        SELECT {_RECORD_COLUMNS}
        FROM loom.memory_records FINAL
        WHERE org = {{org:String}} AND {scope_clause}{tomb_clause}{shown_sql}{after_sql}
        ORDER BY {RECORD_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={"org": org, "lim": int(limit), **scope_params, **shown_params, **after_params},
        settings=FINAL_SKIPS_RESERVED,
    )
    return [_format_ch_record(r) for r in rows]


async def export_memory_record_heads(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[MemoryRecordExportRow]:
    """`export_memory_records` under the Postgres authority: the active keyed heads
    Postgres holds (so a committed write ClickHouse has not received is in and a deleted
    head is out), merged with the rows only ClickHouse holds (unkeyed records, non-active
    records, and when `include_tombstoned` tombstoned records). Each in `RECORD_KEY` order
    past `after`, `limit` rows at most."""
    pg_rows: list[MemoryRecordExportRow] = []
    scope = _pg_scope(scope_type, scope_value)
    if scope is not None and not pg.unstorable(org):
        scope_sql, scope_arg = scope
        shown_sql, shown_args = shown.pg_clause(4)
        after_args: list[Any] = []
        if after is not None:
            first = 4 + len(shown_args)
            shown_sql += (
                f" AND (namespace, schema_name, memory_key, record_id) > "
                f"(${first}, ${first + 1}, ${first + 2}, ${first + 3}::uuid)"
            )
            after_args = [str(v) for v in after]
        rows = await pg.fetch(
            "SELECT r.org, r.namespace, r.schema_id::text AS schema_id, r.schema_name, "
            "r.memory_key, r.memory_id::text AS memory_id, r.record_id::text AS record_id, "
            "r.identity_agent, r.user_id, r.session_id, r.record_json, r.valid_at, "
            "r.valid_to, r.version, r.created_at, r.updated_at, r.source_class, "
            "r.published_label, w.input_namespaces, w.label_set_id, w.reach_removed "
            f"FROM loom.records r {_PG_RECORD_WRITER_LABEL} "
            f"WHERE org = $1 AND {scope_sql}{shown_sql} "
            "ORDER BY namespace, schema_name, memory_key, r.record_id LIMIT $3",
            org,
            scope_arg,
            int(limit),
            *shown_args,
            *after_args,
        )
        pg_rows = [_format_pg_record(r) for r in rows]
    ch = ch or _default_client()
    shown_ch, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    after_sql, after_params = RECORD_KEY.after(after)
    ch_only = (
        " AND (memory_key = '' OR status != 'active' OR tombstoned_at IS NOT NULL)"
        if include_tombstoned
        else " AND tombstoned_at IS NULL AND status != 'tombstoned' "
        "AND (memory_key = '' OR status != 'active')"
    )
    ch_rows = await ch.query_all(
        f"""
        SELECT {_RECORD_COLUMNS}
        FROM loom.memory_records FINAL
        WHERE org = {{org:String}} AND {scope_clause}{ch_only}{shown_ch}{after_sql}
        ORDER BY {RECORD_KEY.order()}
        LIMIT {{lim:UInt64}}
        """,
        params={
            "org": org,
            "lim": int(limit),
            **scope_params,
            **shown_params,
            **after_params,
        },
        settings=FINAL_SKIPS_RESERVED,
    )
    seen = {r["record_id"] for r in pg_rows}
    merged = list(pg_rows)
    for r in ch_rows:
        formatted = _format_ch_record(r)
        if formatted["record_id"] not in seen:
            merged.append(formatted)
    merged.sort(key=RECORD_KEY.of)
    return merged[:limit]


async def export_knowledge(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[ChunkExportRow]:
    """Read loom.chunks rows in a namespace scope, or the ones one user wrote, in
    `KNOWLEDGE_KEY` order past `after`: a chunk's rows of every version under one model
    tie, so a page serves them whole."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    after_sql, after_params = KNOWLEDGE_KEY.after(after)
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, source_uri, chunk_idx, content, context, tags, doc_metadata,
               chunk_metadata, ingested_at, doc_superseded_at, embedding_model,
               embedding_dim
        FROM loom.chunks
        WHERE org = {{org:String}} AND {scope_clause}{shown_sql}{after_sql}
        ORDER BY {KNOWLEDGE_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={"org": org, "lim": int(limit), **scope_params, **shown_params, **after_params},
    )
    return cast("list[ChunkExportRow]", rows)


# The text a conversation row carries, counted against the section's byte budget.
_CONVERSATION_BYTES = "length(content) + length(reasoning) + length(metadata)"
_CONVERSATION_ORDER = "namespace, thread_id, ts, msg_id"
_CONVERSATION_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "thread_id",
    "msg_id",
    "role",
    "content",
    "reasoning",
    "metadata",
    "tokens",
    "run_id",
    "ts",
    "is_saved",
    "saved_at",
    "tombstoned_at",
)


def _from_states(column: str) -> str:
    """A conversation export column under the Postgres authority, read through
    `gone_join` and `state_join`."""
    if column == "tombstoned_at":
        return turn_liveness.joined_tombstoned_column()
    if column == "user_id":
        return f"{turn_saves.user_column()} AS user_id"
    if column == "is_saved":
        return f"{turn_saves.saved_column()} AS is_saved"
    if column == "saved_at":
        return f"{turn_saves.saved_at_column()} AS saved_at"
    return column


async def export_conversations(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    max_bytes: int,
    as_of: datetime,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> tuple[list[ConversationExportRow], bool]:
    """Read loom.conversations rows (transcript turns and saved messages) in a
    namespace scope, or the ones one user owns, oldest first per thread from past
    `after` (`CONVERSATION_KEY`): at most `limit` of them, and whether rows past `limit`
    or past `max_bytes` of text were left out. Only turns stamped no later than `as_of`
    (the export's first page) are read.

    The copies of one turn tie on the key (a tombstone beside the row it deletes), so a
    page holds a turn's copies together: the next page reads past the key. A turn has no
    size cap, so the rows stop at the turn whose copies start once the text before them
    reaches `max_bytes`, and at the last whole turn within `limit` rows; a turn with more
    copies than `limit` is served whole. The first statement finds where they stop from
    the text lengths alone, `limit + 1` rows `WITH TIES`, and counts what it read, which
    says more rows exist. The second reads the text of the rows up to that point. Neither
    reads a turn appended after `as_of`; one written meanwhile with an earlier stamp of
    its own can still be read, and is dropped, as the first statement never measured it.
    A measured copy missing from the read (pushed out by such a write, or deleted
    meanwhile) ends the page before its turn and marks the section truncated, so the next
    page reads that turn whole; the page can then even be empty."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    source, live = "loom.conversations", turn_liveness.stamp_sql()
    columns = ", ".join(_CONVERSATION_COLUMNS)
    if pg.enabled():
        # The scope's tombstones and saved state in the projection, through joins that
        # spill to disk: a user's turns are not a key range of it, so a user scope reads
        # the org's tombstones. A user's turns are its own and those it claims
        # (`turn_saves`), so its saved state is read from its claims alone.
        bound = "org = {org:String}"
        if scope_type == "user_id":
            saves = turn_saves.claimed_bound(bound, "{scope:String}")
            scope_clause = f"{turn_saves.user_column()} = {{scope:String}}"
        else:
            bound = saves = f"{bound} AND {scope_clause}"
        source += turn_liveness.gone_join(bound) + turn_saves.state_join(saves)
        live = turn_liveness.joined_live_sql()
        columns = ", ".join(map(_from_states, _CONVERSATION_COLUMNS))
    tomb_clause = "" if include_tombstoned else f" AND {live}"
    after_sql, after_params = CONVERSATION_KEY.after(after)
    where = (
        f"org = {{org:String}} AND {scope_clause}"
        f" AND ts <= {{as_of:DateTime64(3)}}{tomb_clause}{shown_sql}{after_sql}"
    )
    read_settings = turn_liveness.GONE_JOIN_SETTINGS if pg.enabled() else None
    params: dict[str, Any] = {
        "org": org,
        "as_of": as_of,
        **scope_params,
        **shown_params,
        **after_params,
    }
    # A turn's sums depend only on the rows before it, so the windows need only the rows
    # the page can hold, plus the turn past them. The default frame of an ordered window
    # runs to the last row tying with the current one, so `group_before` is the text
    # before the turn's first copy.
    sizes = await ch.query_all(
        f"""
        SELECT namespace, thread_id, ts, msg_id, row_bytes, rows_read
        FROM (
            SELECT namespace, thread_id, ts, msg_id, row_bytes,
                   sum(row_bytes) OVER (ORDER BY {_CONVERSATION_ORDER})
                     - sum(row_bytes) OVER (PARTITION BY {_CONVERSATION_ORDER}) AS group_before,
                   count() OVER () AS rows_read
            FROM (
                SELECT namespace, thread_id, ts, msg_id, {_CONVERSATION_BYTES} AS row_bytes
                FROM {source}
                WHERE {where}
                ORDER BY {_CONVERSATION_ORDER}
                LIMIT {{lim:UInt64}} WITH TIES
            )
        )
        WHERE group_before < {{max_bytes:UInt64}}
        ORDER BY {_CONVERSATION_ORDER}
        """,
        params={**params, "lim": int(limit) + 1, "max_bytes": int(max_bytes)},
        settings=read_settings,
    )
    kept: list[dict[str, Any]] = []
    for _turn, copies in groupby(sizes, key=CONVERSATION_KEY.of):
        turn = list(copies)
        if kept and len(kept) + len(turn) > limit:
            break
        kept += turn
    if not kept:
        return [], False
    # A turn with more copies than a page leaves no row past it in the read: another page
    # may follow.
    more = len(kept) < int(sizes[0]["rows_read"]) or len(kept) > limit
    last = kept[-1]
    rows = await ch.query_all(
        f"""
        SELECT {columns}, {_CONVERSATION_BYTES} AS row_bytes
        FROM {source}
        WHERE {where}
          AND ({_CONVERSATION_ORDER}) <= ({{last_ns:String}}, {{last_tid:String}},
                                          {{last_ts:DateTime64(3)}}, {{last_mid:String}})
        ORDER BY {_CONVERSATION_ORDER}
        LIMIT {{kept:UInt64}}
        """,
        params={
            **params,
            "last_ns": last["namespace"],
            "last_tid": last["thread_id"],
            "last_ts": last["ts"],
            "last_mid": last["msg_id"],
            "kept": len(kept),
        },
        settings=read_settings,
    )
    # Keyed by size too: two copies of one turn tie on the sort key, and the read may
    # return a copy the size pass did not count.
    measured = Counter(_turn_key(s) for s in kept)
    served: list[dict[str, Any]] = []
    for r in rows:
        key = _turn_key(r)
        del r["row_bytes"]
        if measured[key] > 0:
            measured[key] -= 1
            served.append(r)
    # The next page reads past the last turn served, so the page ends before the first
    # turn the read did not return whole: the next page reads that turn's copies again.
    short = [key[:4] for key, n in measured.items() if n > 0]
    if short:
        first = min(short)
        served = [r for r in served if CONVERSATION_KEY.of(r) < first]
    return cast("list[ConversationExportRow]", served), more or bool(short)


def _turn_key(row: dict[str, Any]) -> tuple[Any, ...]:
    return (row["namespace"], row["thread_id"], row["ts"], row["msg_id"], int(row["row_bytes"]))


async def export_conversation_threads(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[ConversationThreadExportRow]:
    """Read loom.conversation_threads rows (titles and metadata) in a
    namespace scope, or the ones one user owns, in `THREAD_KEY` order past `after`."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    tomb_clause = "" if include_tombstoned else " AND tombstoned_at IS NULL"
    after_sql, after_params = THREAD_KEY.after(after)
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, thread_id, title, metadata, run_id,
               created_at, updated_at, tombstoned_at
        FROM loom.conversation_threads FINAL
        WHERE org = {{org:String}} AND {scope_clause}{tomb_clause}{shown_sql}{after_sql}
        ORDER BY {THREAD_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={"org": org, "lim": int(limit), **scope_params, **shown_params, **after_params},
    )
    return cast("list[ConversationThreadExportRow]", rows)


# The columns of a thread's export row, in `export_conversation_threads`' order.
_THREAD_COLUMNS = (
    "org, namespace, agent, user_id, thread_id, title, metadata, run_id, created_at, updated_at"
)


async def export_conversation_thread_heads(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    include_tombstoned: bool,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    ch: _CHClient | None = None,
) -> list[ConversationThreadExportRow]:
    """`export_conversation_threads` under the Postgres authority: the thread heads it
    holds, so a write ClickHouse has not received yet is in and an erased head is out.
    With `include_tombstoned`, also the rows an older build stamped deleted, which only
    ClickHouse holds. Each in `THREAD_KEY` order past `after`, `limit` rows at most."""
    out: list[dict[str, Any]] = []
    scope = _pg_scope(scope_type, scope_value)
    if scope is not None and not pg.unstorable(org):
        scope_sql, scope_arg = scope
        shown_sql, shown_args = shown.pg_clause(4)
        after_args: list[Any] = []
        if after is not None:
            first = 4 + len(shown_args)
            shown_sql += f" AND (namespace, thread_id) > (${first}, ${first + 1})"
            after_args = list(after)
        rows = await pg.fetch(
            f"SELECT {_THREAD_COLUMNS} FROM loom.conversation_threads "
            f"WHERE org = $1 AND {scope_sql}{shown_sql} ORDER BY namespace, thread_id LIMIT $3",
            org,
            scope_arg,
            int(limit),
            *shown_args,
            *after_args,
        )
        out = [
            {
                **dict(r),
                "created_at": to_naive_utc(r["created_at"]),
                "updated_at": to_naive_utc(r["updated_at"]),
                "tombstoned_at": None,
            }
            for r in rows
        ]
    if include_tombstoned:
        ch = ch or _default_client()
        shown_ch, shown_params = shown.clause()
        scope_clause, scope_params = _scope_clause(scope_type, scope_value)
        after_sql, after_params = THREAD_KEY.after(after)
        out += await ch.query_all(
            f"""
            SELECT {_THREAD_COLUMNS}, tombstoned_at
            FROM loom.conversation_threads FINAL
            WHERE org = {{org:String}} AND {scope_clause}
              AND tombstoned_at IS NOT NULL{shown_ch}{after_sql}
            ORDER BY {THREAD_KEY.order()}
            LIMIT {{lim:UInt64}}
            """,
            params={
                "org": org,
                "lim": int(limit),
                **scope_params,
                **shown_params,
                **after_params,
            },
        )
        out.sort(key=lambda r: (r["namespace"], r["thread_id"]))
    return cast("list[ConversationThreadExportRow]", out[:limit])


def _event_bounds(
    key: Key, after: Sequence[Any] | None, as_of: datetime | None
) -> tuple[str, dict[str, Any]]:
    """The ledger's or the audit log's position and as-of terms."""
    sql, params = key.after(after)
    if as_of is not None:
        sql += " AND ts <= {as_of:DateTime64(3)}"
        params["as_of"] = as_of
    return sql, params


async def export_agent_events(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    as_of: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[AgentEventExportRow]:
    """Read masked event rows in one scope in `LEDGER_KEY` order past `after`, none
    stamped after `as_of`."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    scope_clause, scope_params = _scope_clause(scope_type, scope_value)
    bound_sql, bound_params = _event_bounds(LEDGER_KEY, after, as_of)
    rows = await ch.query_all(
        f"""
        SELECT ts, org, namespace, agent, user_id, session_id, operation, request_id,
               trace_id, latency_ms, input_tokens,
               output_tokens, embedding_tokens, upstream_cost_usd, bytes_written,
               success, error_code, kind, args
        FROM {MASKED_EVENTS}
        WHERE org = {{org:String}} AND {scope_clause}{shown_sql}{bound_sql}
        ORDER BY {LEDGER_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={"org": org, "lim": int(limit), **scope_params, **shown_params, **bound_params},
    )
    return cast("list[AgentEventExportRow]", rows)


async def export_audit_namespaces(
    org: str,
    namespaces: list[str],
    *,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    as_of: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[AuditExportRow]:
    """Audit rows tagged with one of these namespaces: under `-`, the org's own and those
    of the erasures that span namespaces, which `erasure_rows_shown` decides. In
    `AUDIT_KEY` order past `after`, none stamped after `as_of`."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    erasures, erasure_params = erasure_rows_shown(org, shown.hidden, shown.collections)
    scope_clause, scope_params = one_of("namespace", namespaces, "scope_names")
    bound_sql, bound_params = _event_bounds(AUDIT_KEY, after, as_of)
    rows = await ch.query_all(
        f"""
        SELECT ts, event_type, org, namespace, actor, subject, request_id
        FROM loom.audit_log
        WHERE org = {{org:String}} AND {scope_clause}{shown_sql}{erasures}{bound_sql}
        ORDER BY {AUDIT_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={
            "org": org,
            "lim": int(limit),
            **scope_params,
            **shown_params,
            **erasure_params,
            **bound_params,
        },
    )
    return cast("list[AuditExportRow]", rows)


async def export_audit_by_subject_substring(
    org: str,
    needle: str,
    *,
    limit: int,
    shown: Shown = _EVERY,
    after: Sequence[Any] | None = None,
    as_of: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[AuditExportRow]:
    """The audit rows whose stored `subject`, a JSON text, holds `needle`: the table has
    no user_id column, so a user's export reads its candidates by substring. The stored
    subject can hold a name its reader is not answered, so a row read here is a candidate:
    the export serves it when a part of its subject that the caller is answered as stored
    holds the needle (`server.erasure.app.handlers._audit_page`, which reads what an
    answer keeps by `failure_reason.kept_as_stored`). An erasure's rows under `-` are
    shown as `erasure_rows_shown` decides. In `AUDIT_KEY` order past `after`, none stamped
    after `as_of`."""
    ch = ch or _default_client()
    shown_sql, shown_params = shown.clause()
    erasures, erasure_params = erasure_rows_shown(org, shown.hidden, shown.collections)
    bound_sql, bound_params = _event_bounds(AUDIT_KEY, after, as_of)
    rows = await ch.query_all(
        f"""
        SELECT ts, event_type, org, namespace, actor, subject, request_id
        FROM loom.audit_log
        WHERE org = {{org:String}}
          AND position(subject, {{needle:String}}) > 0{shown_sql}{erasures}{bound_sql}
        ORDER BY {AUDIT_KEY.order()}
        LIMIT {{lim:UInt64}} WITH TIES
        """,
        params={
            "org": org,
            "needle": needle,
            "lim": int(limit),
            **shown_params,
            **erasure_params,
            **bound_params,
        },
    )
    return cast("list[AuditExportRow]", rows)

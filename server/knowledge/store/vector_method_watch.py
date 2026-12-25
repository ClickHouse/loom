"""Every statement of the vector method threshold watch: the size of each vector scope,
its vector legs and its write-time conflict check's p95 from the ledger, and its
`threshold/<class>/<scope>` and `not_helping/<class>/<scope>` state rows.

The size reads count the physical rows of every vector base table, and of each graph
table with its active parts, by the key columns alone, every org's at once: each is
bounded in threads, priority and time. A scope's slots live in the state table of its
class (`loom.memory_vector_state` for memory, `loom.chunk_vector_state` for every other
class, which is Postgres's under the Postgres authority) and are written only by the
watch, under its lease, through core's state module (`write_report_slots`).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import pg
from server.core.datetimes import as_aware_utc, utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_TABLES, VectorClass
from server.core.vectors.index.domain import ReportSlot
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX

CHUNK_STATE: Final = "loom.chunk_vector_state"
MEMORY_STATE: Final = "loom.memory_vector_state"
THRESHOLD: Final = "threshold"
NOT_HELPING: Final = "not_helping"
WATCH_ACTOR: Final = "vector_method_watch"
# Each size read scans the key columns of every org's rows: it stays in the background.
_SIZE_SETTINGS: Final[dict[str, Any]] = {"max_execution_time": 60, "max_threads": 2, "priority": 10}
# The scope a base table's rows belong to: memory facts by their own scope, memory chunks
# as `chunks`, every other table namespace-wide.
_SCOPE_OF: Final[Mapping[str, str]] = {
    "loom.memory_embeddings": "toString(scope)",
    "loom.memory_chunks": "'chunks'",
}
# The graph tables a scope serving `hnsw` reads, with the scope of their rows.
GRAPH_TABLES: Final[Mapping[VectorClass, tuple[str, str]]] = {
    "documents": ("loom.chunk_vectors", "''"),
    "memory": ("loom.memory_vectors", "toString(scope)"),
}


def slot(kind: str, cls: VectorClass, scope: str) -> str:
    """A scope's threshold or not-helping slot. A scope can hold `/` (a branch name), so
    the name is looked up whole and never parsed."""
    return f"{kind}/{cls}/{scope}"


def state_table(cls: VectorClass) -> str:
    """The state table that holds the slots of `cls`."""
    return MEMORY_STATE if cls == "memory" else CHUNK_STATE


def _size_sql(table: str, scope: str) -> str:
    return (
        f"SELECT org, namespace, {scope} AS scope, count() AS rows FROM {table} "
        "GROUP BY org, namespace, scope"
    )


def _graph_sql(table: str, scope: str) -> str:
    return (
        f"SELECT org, namespace, {scope} AS scope, count() AS rows, "
        f"uniqExact(_part) AS parts FROM {table} GROUP BY org, namespace, scope"
    )


# Every vector leg of the window, by org and leg note.
LEDGER_LEGS_SQL: Final = (
    "SELECT org, leg, count() AS reads FROM loom.agent_events "
    "ARRAY JOIN JSONExtract(args['out_vector_legs'], 'Array(String)') AS leg "
    "WHERE ts >= now64(3) - toIntervalSecond({window:UInt32}) "
    "AND mapContains(args, 'out_vector_legs') GROUP BY org, leg"
)
# The write-time conflict check's p95 wall time of each namespace in the window, from the
# `conflict` stage memory.set marks.
_CONFLICT_STAGE: Final = "(?:^|,)conflict=([0-9.]+)"
CONFLICT_P95_SQL: Final = (
    "SELECT org, namespace, quantile(0.95)(toFloat64OrZero("
    f"extract(args['out_stage_ms'], '{_CONFLICT_STAGE}'))) AS conflict_p95_ms "
    "FROM loom.agent_events "
    "WHERE ts >= now64(3) - toIntervalSecond({window:UInt32}) AND operation = 'memory.set' "
    f"AND match(args['out_stage_ms'], '{_CONFLICT_STAGE}') GROUP BY org, namespace"
)
_SLOT_TERM: Final = f"(startsWith(slot, '{THRESHOLD}/') OR startsWith(slot, '{NOT_HELPING}/'))"
_PG_SLOT_TERM: Final = f"(slot LIKE '{THRESHOLD}/%' OR slot LIKE '{NOT_HELPING}/%')"
_PG_SLOTS: Final = (
    "SELECT org, namespace, slot, value, detail, written_at FROM loom.chunk_vector_state "
    f"WHERE {_PG_SLOT_TERM}"
)


class Sized(NamedTuple):
    """The physical rows of one scope's table."""

    cls: VectorClass
    org: str
    namespace: str
    scope: str
    rows: int


class Graph(NamedTuple):
    """One scope's rows and active parts in its graph table."""

    rows: int
    parts: int


class SlotRow(NamedTuple):
    """One threshold or not-helping state row."""

    org: str
    namespace: str
    slot: str
    value: str
    detail: dict[str, Any]
    written_at: datetime


class SlotWrite(NamedTuple):
    """One state row the watch writes."""

    cls: VectorClass
    org: str
    namespace: str
    slot: str
    value: str
    detail: dict[str, Any]


async def scope_rows(*, ch: _CHClient | None = None) -> list[Sized]:
    """The physical rows of every scope of every vector base table. A class of several
    tables takes the rows of its largest one: a search's scan reads one table at a time."""
    client = ch or _default_client()
    largest: dict[tuple[VectorClass, str, str, str], int] = {}
    for cls, tables in CLASS_TABLES.items():
        for spec in tables:
            sql = _size_sql(spec.base, _SCOPE_OF.get(spec.base, "''"))
            for r in await client.query_all(sql, settings=_SIZE_SETTINGS):
                key = (cls, str(r["org"]), str(r["namespace"]), str(r["scope"]))
                largest[key] = max(largest.get(key, 0), int(r["rows"]))
    return [Sized(*key, rows) for key, rows in largest.items()]


async def graph_rows(
    *, ch: _CHClient | None = None
) -> dict[tuple[VectorClass, str, str, str], Graph]:
    """The rows and active parts of every scope's graph, by (class, org, namespace, scope)."""
    client = ch or _default_client()
    out: dict[tuple[VectorClass, str, str, str], Graph] = {}
    for cls, (table, scope) in GRAPH_TABLES.items():
        for r in await client.query_all(_graph_sql(table, scope), settings=_SIZE_SETTINGS):
            key = (cls, str(r["org"]), str(r["namespace"]), str(r["scope"]))
            out[key] = Graph(int(r["rows"]), int(r["parts"]))
    return out


async def ledger_legs(*, window_s: int, ch: _CHClient | None = None) -> list[tuple[str, str, int]]:
    """Every (org, leg note, reads) of the window."""
    rows = await (ch or _default_client()).query_all(
        LEDGER_LEGS_SQL, {"window": window_s}, settings=_SIZE_SETTINGS
    )
    return [(str(r["org"]), str(r["leg"]), int(r["reads"])) for r in rows]


async def conflict_p95(
    *, window_s: int, ch: _CHClient | None = None
) -> dict[tuple[str, str], float]:
    """The conflict check's p95 milliseconds of each (org, namespace) that wrote in the
    window."""
    rows = await (ch or _default_client()).query_all(
        CONFLICT_P95_SQL, {"window": window_s}, settings=_SIZE_SETTINGS
    )
    return {(str(r["org"]), str(r["namespace"])): float(r["conflict_p95_ms"]) for r in rows}


def _detail(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _slot_row(r: Mapping[str, Any]) -> SlotRow:
    return SlotRow(
        str(r["org"]),
        str(r["namespace"]),
        str(r["slot"]),
        str(r["value"]),
        _detail(r.get("detail")),
        as_aware_utc(r["written_at"]) or utc_now(),
    )


async def report_slots(org: str | None = None, *, ch: _CHClient | None = None) -> list[SlotRow]:
    """Every threshold and not-helping row of `org`, or of every org with None, from both
    state tables."""
    client = ch or _default_client()
    where = "" if org is None else " AND org = {org:String}"
    params = {} if org is None else {"org": org}
    tables = [MEMORY_STATE] if pg.enabled() else [MEMORY_STATE, CHUNK_STATE]
    rows: list[SlotRow] = []
    for table in tables:
        sql = (
            "SELECT org, namespace, slot, value, detail, written_at "
            f"FROM {table} FINAL WHERE {_SLOT_TERM}{where}"
        )
        rows += [_slot_row(r) for r in await client.query_all(sql, params)]
    if pg.enabled():
        if org is None:
            found = await pg.fetch(_PG_SLOTS)
        elif pg.unstorable(org):
            found = []
        else:
            found = await pg.fetch(_PG_SLOTS + " AND org = $1", org)
        rows += [_slot_row(r) for r in found]
    return rows


async def scope_slots(
    org: str, namespace: str, cls: VectorClass, scope: str, *, ch: _CHClient | None = None
) -> list[SlotRow]:
    """The threshold and not-helping rows of one scope."""
    names = [slot(THRESHOLD, cls, scope), slot(NOT_HELPING, cls, scope)]
    table = state_table(cls)
    if table == CHUNK_STATE and pg.enabled():
        if pg.unstorable([org, namespace, *names]):
            return []
        found = await pg.fetch(
            "SELECT org, namespace, slot, value, detail, written_at FROM loom.chunk_vector_state "
            "WHERE org = $1 AND namespace = $2 AND slot = ANY($3::text[])",
            org,
            namespace,
            names,
        )
        return [_slot_row(r) for r in found]
    sql = (
        f"SELECT org, namespace, slot, value, detail, written_at FROM {table} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND slot IN {slots:Array(String)}"
    )
    params = {"org": org, "ns": namespace, "slots": names}
    return [_slot_row(r) for r in await (ch or _default_client()).query_all(sql, params)]


async def write_slots(writes: Sequence[SlotWrite], *, ch: _CHClient | None = None) -> None:
    """Write each slot row to its class's state table."""
    for spec, cls_rows in (
        (MEMORY_INDEX, [w for w in writes if w.cls == "memory"]),
        (DOCUMENT_INDEX, [w for w in writes if w.cls != "memory"]),
    ):
        rows = [
            ReportSlot(
                w.org,
                w.namespace,
                w.cls,
                w.slot,
                w.value,
                json.dumps(w.detail, sort_keys=True, separators=(",", ":")),
            )
            for w in cls_rows
        ]
        await index_state.write_report_slots(spec, rows, actor=WATCH_ACTOR, ch=ch)

"""Every statement of the vector method threshold watch: the size of each vector scope,
its vector legs and its write-time conflict check's p95 from the ledger, and its
`threshold/<class>/<scope>` and `not_helping/<class>/<scope>` state rows.

The size reads count the physical rows of every vector base table, and of each graph
table with its active parts, by the key columns alone, every org's at once: each is
bounded in threads, priority and time. A document scope counts the serving model's rows
alone, the only ones its scan reads, since the model is in `loom.chunks`' key. A scope's
slots live in the state table of its class (`state_spec`: `loom.memory_vector_state` for
memory, `loom.chunk_vector_state` for documents, which is Postgres's under the Postgres
authority, and `loom.<class>_vector_state` for each other class) and are written only by
the watch, under its lease, through core's state module (`write_report_slots`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import pg
from server.core.datetimes import as_aware_utc, utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CLASS_TABLES, VECTOR_CLASSES, VectorClass
from server.core.vectors.index.domain import IndexSpec, ReportSlot, detail_of
from server.memory.domain.vector_index import state_spec

THRESHOLD: Final = "threshold"
NOT_HELPING: Final = "not_helping"
WATCH_ACTOR: Final = "vector_method_watch"
# Each size read scans the key columns of every org's rows, and the watch's live chunk
# count (`vector_index.live_chunks`) one namespace's chunks: they stay in the background.
SIZE_SETTINGS: Final[dict[str, Any]] = {"max_execution_time": 60, "max_threads": 2, "priority": 10}
# The scope a base table's rows belong to: memory facts by their own scope, memory chunks
# as `chunks`, every other table namespace-wide.
_SCOPE_OF: Final[Mapping[str, str]] = {
    "loom.memory_embeddings": "toString(scope)",
    "loom.memory_chunks": "'chunks'",
}
# The base table of memory's `chunks` scope, whose method follows the private and shared
# scopes': no set gives it a graph of its own.
_CHUNKS_BASE: Final = CLASS_TABLES["memory"][1].base
# The scope of each graph table's rows, which a scope serving `hnsw` reads: its base
# table's (`_SCOPE_OF`), so memory facts by their own scope, memory chunks as `chunks` in
# the chunk graph, and every other class's rows namespace-wide, a conversation's agent
# scopes together, since one build of the namespace fills them all.
_GRAPH_SCOPE_OF: Final[Mapping[str, str]] = {
    graph: _SCOPE_OF.get(spec.base, "''")
    for tables in CLASS_TABLES.values()
    for spec in tables
    for graph in spec.graph
}


def slot(kind: str, cls: VectorClass, scope: str) -> str:
    """A scope's threshold or not-helping slot. A scope can hold `/` (a branch name), so
    the name is looked up whole and never parsed."""
    return f"{kind}/{cls}/{scope}"


# The index whose state table holds each class's slots, and those indexes, each once.
_SPEC_OF: Final[Mapping[str, IndexSpec]] = {c: state_spec(c) for c in VECTOR_CLASSES}
STATE_SPECS: Final[tuple[IndexSpec, ...]] = tuple(dict.fromkeys(_SPEC_OF.values()))


# The term a base table's size read adds: a document scan reads one model's rows, a key
# range. Its hidden, superseded and retired rows of that model stay counted: they share
# the granules the scan reads, as the retired-version purge's module says.
_SIZE_WHERE: Final[Mapping[str, str]] = {"loom.chunks": " WHERE embedding_model = {model:String}"}


def _size_sql(table: str, scope: str) -> str:
    return (
        f"SELECT org, namespace, {scope} AS scope, count() AS rows FROM {table}"
        f"{_SIZE_WHERE.get(table, '')} GROUP BY org, namespace, scope"
    )


def _graph_sql(table: str, scope: str) -> str:
    return (
        f"SELECT org, namespace, {scope} AS scope, count() AS rows, "
        f"uniqExact(_part) AS parts FROM {table} GROUP BY org, namespace, scope"
    )


# The window of a ledger read. `ts` prunes only the month's partition, since it is fourth
# in the sorting key; `ingested_at` lets that column's skip index prune the granules.
_WINDOW: Final = (
    "ingested_at >= now64(3) - toIntervalSecond({window:UInt32}) "
    "AND ts >= now64(3) - toIntervalSecond({window:UInt32})"
)
# The leg notes of each ledger row of the window that noted a vector leg, of one stream:
# only the key the count reads, never the whole args map.
_LEGS_OF: Final = (
    "SELECT org, args['out_vector_legs'] AS legs FROM {table} "
    f"WHERE {_WINDOW} AND mapContains(args, 'out_vector_legs')"
)
# Every vector leg of the window, by org and leg note, from both streams of the ledger: a
# request that read a mirror files its row in `loom.agent_events_private`.
LEDGER_LEGS_SQL: Final = (
    "SELECT org, leg, count() AS reads FROM ("
    + " UNION ALL ".join(
        _LEGS_OF.replace("{table}", t) for t in ("loom.agent_events", "loom.agent_events_private")
    )
    + ") ARRAY JOIN JSONExtract(legs, 'Array(String)') AS leg "
    "GROUP BY org, leg"
)
# The write-time conflict check's p95 wall time of each namespace in the window, from the
# `conflict` stage memory.set marks.
_CONFLICT_STAGE: Final = "(?:^|,)conflict=([0-9.]+)"
CONFLICT_P95_SQL: Final = (
    "SELECT org, namespace, quantile(0.95)(toFloat64OrZero("
    f"extract(args['out_stage_ms'], '{_CONFLICT_STAGE}'))) AS conflict_p95_ms "
    f"FROM loom.agent_events WHERE {_WINDOW} AND operation = 'memory.set' "
    f"AND match(args['out_stage_ms'], '{_CONFLICT_STAGE}') GROUP BY org, namespace"
)
_SLOT_TERM: Final = f"(startsWith(slot, '{THRESHOLD}/') OR startsWith(slot, '{NOT_HELPING}/'))"
_PG_SLOT_TERM: Final = f"(starts_with(slot, '{THRESHOLD}/') OR starts_with(slot, '{NOT_HELPING}/'))"
_PG_SLOTS: Final = (
    "SELECT org, namespace, slot, value, detail, written_at FROM loom.chunk_vector_state "
    f"WHERE {_PG_SLOT_TERM}"
)


def _ch_slots(table: str, where: str) -> str:
    """The threshold and not-helping rows of one ClickHouse state table, `where` its
    further terms."""
    return (
        f"SELECT org, namespace, slot, value, detail, written_at FROM {table} FINAL "
        f"WHERE {_SLOT_TERM}{where}"
    )


class Sized(NamedTuple):
    """The physical rows of one scope's table."""

    cls: VectorClass
    org: str
    namespace: str
    scope: str
    rows: int
    # Whether a set can ask a graph for the scope: its class has a graph table
    # (`ClassTables.graph`), whichever of its base tables holds the most rows. Memory's
    # `chunks` scope follows the method of the memory scopes, and no set writes it.
    graphed: bool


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


async def scope_rows(*, model: str, ch: _CHClient | None = None) -> list[Sized]:
    """The physical rows of every scope of every vector base table, a document scope's of
    the serving `model`. A class of several tables takes the rows of its largest one: a
    search's scan reads one table at a time."""
    client = ch or _default_client()
    largest: dict[tuple[VectorClass, str, str, str], Sized] = {}
    for cls, tables in CLASS_TABLES.items():
        for spec in tables:
            sql = _size_sql(spec.base, _SCOPE_OF.get(spec.base, "''"))
            params = {"model": model} if spec.base in _SIZE_WHERE else None
            graphed = bool(tables[0].graph) and spec.base != _CHUNKS_BASE
            for r in await client.query_all(sql, params, settings=SIZE_SETTINGS):
                key = (cls, str(r["org"]), str(r["namespace"]), str(r["scope"]))
                rows = int(r["rows"])
                if key not in largest or largest[key].rows < rows:
                    largest[key] = Sized(*key, rows, graphed)
    return list(largest.values())


async def graph_rows(*, ch: _CHClient | None = None) -> dict[tuple[str, str, str, str], Graph]:
    """The rows and active parts of every scope's graph, by (graph table, org, namespace,
    scope), each table apart: a document namespace's index is in one of four, and in two
    while it moves, of which the scope's graph slot names the one it serves
    (`methods.MethodState.table`)."""
    client = ch or _default_client()
    out: dict[tuple[str, str, str, str], Graph] = {}
    for table, scope in _GRAPH_SCOPE_OF.items():
        for r in await client.query_all(_graph_sql(table, scope), settings=SIZE_SETTINGS):
            key = (table, str(r["org"]), str(r["namespace"]), str(r["scope"]))
            out[key] = Graph(int(r["rows"]), int(r["parts"]))
    return out


async def ledger_legs(*, window_s: int, ch: _CHClient | None = None) -> list[tuple[str, str, int]]:
    """Every (org, leg note, reads) of the window."""
    rows = await (ch or _default_client()).query_all(
        LEDGER_LEGS_SQL, {"window": window_s}, settings=SIZE_SETTINGS
    )
    return [(str(r["org"]), str(r["leg"]), int(r["reads"])) for r in rows]


async def conflict_p95(
    *, window_s: int, ch: _CHClient | None = None
) -> dict[tuple[str, str], float]:
    """The conflict check's p95 milliseconds of each (org, namespace) that wrote in the
    window."""
    rows = await (ch or _default_client()).query_all(
        CONFLICT_P95_SQL, {"window": window_s}, settings=SIZE_SETTINGS
    )
    return {(str(r["org"]), str(r["namespace"])): float(r["conflict_p95_ms"]) for r in rows}


def _slot_row(r: Mapping[str, Any]) -> SlotRow:
    return SlotRow(
        str(r["org"]),
        str(r["namespace"]),
        str(r["slot"]),
        str(r["value"]),
        detail_of(r.get("detail")) or {},
        as_aware_utc(r["written_at"]) or utc_now(),
    )


async def report_slots(org: str | None = None, *, ch: _CHClient | None = None) -> list[SlotRow]:
    """Every threshold and not-helping row of `org`, or of every org with None, from every
    state table that holds a class's slots, read together."""
    found = await asyncio.gather(*(_org_rows(spec, org, ch) for spec in STATE_SPECS))
    return [r for rows in found for r in rows]


async def _org_rows(spec: IndexSpec, org: str | None, ch: _CHClient | None) -> list[SlotRow]:
    """Every threshold and not-helping row of `org`, or of every org with None, in one
    index's state table."""
    if index_state.in_postgres(spec):
        if org is None:
            return [_slot_row(r) for r in await pg.fetch(_PG_SLOTS)]
        if pg.unstorable(org):
            return []
        return [_slot_row(r) for r in await pg.fetch(_PG_SLOTS + " AND org = $1", org)]
    where = "" if org is None else " AND org = {org:String}"
    params = {} if org is None else {"org": org}
    rows = await (ch or _default_client()).query_all(_ch_slots(spec.state_table, where), params)
    return [_slot_row(r) for r in rows]


async def namespace_slots(
    org: str,
    namespace: str,
    classes: Collection[VectorClass],
    *,
    ch: _CHClient | None = None,
) -> dict[VectorClass, list[SlotRow]]:
    """The threshold and not-helping rows of every scope of each of `classes` in one
    namespace, by class: one read of each state table that holds their slots, the reads
    together."""
    by_class: dict[str, list[SlotRow]] = {cls: [] for cls in classes}
    specs = dict.fromkeys(state_spec(cls) for cls in classes)
    found = await asyncio.gather(*(_namespace_rows(s, org, namespace, ch) for s in specs))
    for r in (r for rows in found for r in rows):
        # `<kind>/<class>/<scope>`: a class holds no `/`.
        if (held := by_class.get(r.slot.split("/", 2)[1])) is not None:
            held.append(r)
    return {cls: by_class[cls] for cls in classes}


async def _namespace_rows(
    spec: IndexSpec, org: str, namespace: str, ch: _CHClient | None
) -> list[SlotRow]:
    """Every threshold and not-helping row of one namespace in one index's state table."""
    if index_state.in_postgres(spec):
        if pg.unstorable([org, namespace]):
            return []
        found = await pg.fetch(_PG_SLOTS + " AND org = $1 AND namespace = $2", org, namespace)
        return [_slot_row(r) for r in found]
    sql = _ch_slots(spec.state_table, " AND org = {org:String} AND namespace = {ns:String}")
    params = {"org": org, "ns": namespace}
    return [_slot_row(r) for r in await (ch or _default_client()).query_all(sql, params)]


async def write_slots(rows: Sequence[ReportSlot], *, ch: _CHClient | None = None) -> None:
    """Write each slot row to its class's state table (`state_spec`)."""
    for spec in STATE_SPECS:
        mine = [r for r in rows if _SPEC_OF[r.vector_class] == spec]
        await index_state.write_report_slots(spec, mine, actor=WATCH_ACTOR, ch=ch)

"""Every statement on an index's state table, and the state of an org's indexes, one
statement per org, cached. Each function takes the plane's `IndexSpec`.

Every state row is written by an `INSERT ... SELECT` that names its version: the later
of `now64(3)`, the clock of the replica that runs the statement, and one millisecond
after the slot's newest row, which the statement reads with sequential consistency. A
slot's rows therefore order as they were written, whichever replica wrote each, and the
statement's block differs from the last one's. The order holds where that read sees
every acknowledged insert: on a self-hosted replicated cluster it can miss a row another
replica wrote, and `loom doctor`'s `replica_consistency` line warns. A row left to the
column's default is dropped as a duplicate when the same fact is written twice (the
table deduplicates identical inserted blocks), and a second reset must land.

A write asks which of its namespaces take an index row, on every batch, so the answer
is the org's state rows read once and kept `STATE_CACHE_SECONDS`, with the set of
namespaces whose index takes rows computed at that read: those with a build unit whose
graph is asked for (`domain.asks_graph`: a `method` row that says `hnsw`, or a graph's
build with no override), and those whose `build` row keeps a graph serving, as a move to
another method does until its check passes (`domain.graphs_of`). An org that has such a
namespace also keeps the width the table's index is declared for: only vectors of that
width get an index row. Fail closed: an org whose state cannot be read has no index,
so a writer writes no index row. The state is rows in ClickHouse; a process that loses
its cache reads them again.

Two processes whose caches differ in age disagree for at most one cache period about a
namespace whose method changed. A row written inside that period plus a write's time
limit can lack its index row, so an index is whole only once the rows of that window
have been copied into it; an index row written after the method was turned off is
dropped with the partition.

A search asks more of an org that has such a namespace: each namespace's state with
its ages by ClickHouse's clock, and the age of the newest beat of a process below the
state table's migration, and of one below `DEFAULT_GRAPH_MIGRATION` too, which writes no
index row of a graph asked for with no `hnsw` method row (`verified_states`), kept as
long. The beats are the deployment's, so one read of them serves every org. Fail closed
here too: a search that cannot read them reads no index.

A read of the org's state or of the beats, which a request makes when this process holds
none or an expired one, reads past the request's scope: every namespace of the org, every
process sharing the store. It is the request's private work (`ch.uncounted_in_request`),
so what the request counts in its `Server-Timing` and its ledger row is the same whatever
other namespaces hold and whether another request read first.

`request_reset`, `request_reset_every_index` and `request_restore_reset` are the writers
of the `reset` slot, `request_purge` of the `purge` slot and `request_purge_within` of the
`purge_due` slot. The index build writes the `build` slot, and the graph slot once, when
it places a namespace's index in one of its graph tables (`write_graph_slot`); a
write copies its index rows into the table that slot names (`copy_tables`).

With the vector index memory budget at 0 every index is turned off for the deployment:
every org reads as having no indexed namespace (`budget.switched_off`), no build runs,
and a write's index targets (`copy_tables`, `index_targets`) send no statement.
A memory write still reads the org's cached state (`slot_values`) to find its `ivf`
scopes, whose coded copies keep taking rows. A removal on any plane still reads it too,
and writes the purge request of a namespace whose method is `ivf`, or of any namespace
when the state cannot be read, as with the index on (`request_purge`).

Under the Postgres authority the state of a spec that says `state_in_postgres` (the
document index's) is Postgres's alone: each function here sends `pg_state`'s statement
in place of ClickHouse's, and Postgres decides each write under the held row's lock, so
the order above holds on every cluster shape. An org's state read there holds each row's
namespace, slot and value alone, which is all its callers read. The memory index's state
stays in ClickHouse in both modes.
"""

from __future__ import annotations

import functools
import json
import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import instances, naming, pg
from server.core.ch import decision_reads, own_write_reads, uncounted_in_request
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl
from server.core.vectors.index import pg_state
from server.core.vectors.index.budget import switched_off
from server.core.vectors.index.domain import (
    BUILD,
    BUILD_TIMES,
    DEFAULT,
    DEFAULT_GRAPH_MIGRATION,
    DROP_PENDING,
    FILL_SLOTS,
    FILL_STARTED_AT,
    FILL_TIME_LIMIT_SECONDS,
    GRAPH,
    GRAPH_BUILDS,
    GRAPH_BYTES,
    HNSW,
    IVF,
    METHOD,
    MOVE_HOLDING,
    PURGE,
    PURGE_DUE,
    PURGE_WINDOW_SECONDS,
    READY,
    READY_AT,
    REPORT_KINDS,
    RESET,
    RESET_ERASURE,
    RESET_RESTORE,
    SERVING,
    STATE_CACHE_SECONDS,
    HeldBytes,
    IndexSpec,
    IndexState,
    Move,
    ReportSlot,
    asks_clusters,
    build_targets,
    by_upgrade,
    clustered_reset,
    detail_of,
    discovery_lists,
    graphs_of,
    index_state,
    keeps_graph,
    keeps_old_graph,
    reset_pending,
    reset_version,
    row_move,
    scope_prefix,
    slot_value,
    unit_slot,
    writable_slot,
)
from server.core.vectors.index.domain import (
    copy_tables as copy_tables_in,
)

log = logging.getLogger(__name__)

# The statement's read of the slot's newest row sees a row another replica wrote.
STATE_WRITE_SETTINGS: dict[str, Any] = {"select_sequential_consistency": 1}

_STATE_COLUMNS = "(org, namespace, slot, value, detail, actor, written_at)"
# An erasure's reset whose partition drop is still to come, by its `detail`.
_PENDING_DETAIL = (
    f"JSONExtractString(detail, 'reason') = '{RESET_ERASURE}' "
    f"AND JSONExtractString(detail, 'drop') = '{DROP_PENDING}'"
)
# A reset whose newest row is an erasure's with its partition drop to come.
_DROP_PENDING = f"slot = '{RESET}' AND {_PENDING_DETAIL}"


def _keeps_old_graph_sql(value: str, detail: str) -> str:
    """A `build` row of value `value` and detail `detail`, not `ready`, of a build that
    keeps the graph it replaces serving (`domain.keeps_old_graph`): its graph's figures
    are under `GRAPH`."""
    return (
        f"({value} != '{READY}' AND JSONExtractString({detail}, '{SERVING}') = '{HNSW}' "
        f"AND JSONType({detail}, '{GRAPH}') = 'Object')"
    )


_KEEPS_OLD_GRAPH = _keeps_old_graph_sql("value", "detail")
_GRAPH_BUILD_VALUES = ", ".join(f"'{v}'" for v in sorted(GRAPH_BUILDS))


def _graph_build_sql(value: str, detail: str) -> str:
    """A `build` row of value `value` and detail `detail` of a graph's build
    (`domain.builds_graph`)."""
    return (
        f"({value} IN ({_GRAPH_BUILD_VALUES}) AND JSONExtractString({detail}, 'method') = '{HNSW}')"
    )


_GRAPH_BUILD = _graph_build_sql("value", "detail")


def _asks_graph_sql(method: str, reset: str, graph_build: str) -> str:
    """A build unit whose graph is asked for (`domain.asks_graph`), of its method
    `method`, whether it reads a reset (`reset`) and whether its own `build` row is of a
    graph's build (`graph_build`)."""
    return f"({method} = '{HNSW}' OR ({method} IN ('', '{DEFAULT}') AND {reset} AND {graph_build}))"


# The close of a purge window opened now.
_WINDOW_END = "now64(3, 'UTC') + toIntervalSecond({window:UInt32})"
# A reset's version, never older than the slot's newest row: `newest` is that row's
# time, and the epoch for a namespace that holds no reset. A reset run on a replica
# whose clock is behind the one that wrote the row before it still replaces that row.
NEXT_VERSION = "greatest(now64(3), newest + toIntervalMillisecond(1))"


def age_ms_sql(key: str) -> str:
    """Milliseconds since the time a row's `detail` holds under `key`, on ClickHouse's
    clock."""
    return (
        "dateDiff('millisecond', parseDateTime64BestEffortOrNull("
        f"JSONExtractString(detail, '{key}'), 3, 'UTC'), now64(3, 'UTC'))"
    )


def write_layered_sql(t: str, slot: str) -> str:
    """The namespace's `slot` row in the state table `t`, newer than the one it holds.
    Its `detail` is three layers, the later over the earlier: the times named in `keep`
    as the row it replaces holds them, the writer's `detail`, and ClickHouse's own clock
    under each key of `stamp`. So the start of a fill statement is the time of the
    replica that runs the insert, and no writer loses a time another writer stamped: the
    statement reads the held row itself, with sequential consistency."""
    return (
        f"INSERT INTO {t} {_STATE_COLUMNS} "
        f"SELECT {{org:String}}, {{ns:String}}, '{slot}', {{value:String}}, "
        "JSONMergePatch(toJSONString(mapFilter((k, v) -> v != '', mapFromArrays("
        "{keep:Array(String)}, arrayMap(k -> JSONExtractString(held, k), "
        "{keep:Array(String)})))), "
        "{detail:String}, toJSONString(mapFromArrays({stamp:Array(String)}, "
        "arrayMap(k -> toString(now64(3, 'UTC')), {stamp:Array(String)})))), "
        f"{{actor:String}}, {NEXT_VERSION} "
        "FROM (SELECT max(written_at) AS newest, argMax(detail, written_at) AS held "
        f"FROM {t} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{slot}')"
    )


# The bound (org, namespace) pairs alone, the narrower scope of a read of their slots or
# their build states.
_PAIRS: Final = "(org, namespace) IN {pairs:Array(Tuple(String, String))}"
OF_PAIRS: Final = f" AND {_PAIRS}"


def read_slots_sql(t: str, *, detail: bool = True) -> str:
    """The rows of the bound slots of the state table `t` (`<of>` stands for a narrower
    scope), with their age on ClickHouse's clock; without their detail for
    `detail=False`."""
    return (
        f"SELECT org, namespace, slot, value, {'detail, ' if detail else ''}"
        "dateDiff('millisecond', written_at, now64(3)) AS age_ms "
        f"FROM {t} FINAL WHERE slot IN {{slots:Array(String)}}<of>"
    )


def models_holding_sql(t: str) -> str:
    """The org, namespace and detail's `model` of every row of the bound slot of the
    state table `t` that holds the bound value."""
    return (
        "SELECT org, namespace, JSONExtractString(detail, 'model') AS model "
        f"FROM {t} FINAL WHERE slot = {{slot:String}} AND value = {{value:String}}"
    )


@functools.cache
def _write_slot_sql(t: str, slot: str) -> str:
    return write_layered_sql(t, writable_slot(slot))


def slot_is(slots: Sequence[str]) -> str:
    """A statement's test of a row's slot against `slots`, names from code."""
    if len(slots) == 1:
        return f"slot = '{slots[0]}'"
    return "slot IN (" + ", ".join(f"'{slot}'" for slot in slots) + ")"


def unit_slots(spec: IndexSpec, kind: str) -> tuple[str, ...]:
    """The `kind` rows of every build unit of a namespace (`domain.unit_slot`): the
    namespace's (`IndexSpec.slot`), and each scope's of a spec with scopes; of an index
    that follows scopes (`IndexSpec.follows`), their `method` rows too, which it reads,
    and its own `reset` row (`IndexSpec.own_reset`)."""
    if spec.follows and kind == RESET:
        return (spec.slot(RESET), spec.own_reset)
    scopes = spec.scopes or (spec.follows if kind == METHOD else ())
    return (spec.slot(kind), *(unit_slot(spec, kind, scope) for scope in scopes))


def fill_slots(spec: IndexSpec) -> tuple[str, ...]:
    """The spec's own names of the rows whose fill starts an erasure waits out
    (`FILL_SLOTS`): the `build` row of every build unit (`unit_slots`) and the
    `clusters` row."""
    return (*unit_slots(spec, BUILD), *(spec.slot(s) for s in FILL_SLOTS if s != BUILD))


def fill_wait_sql(table: str, *, slots: Sequence[str], limit_s: int) -> str:
    """What is left of `limit_s` since the newest fill start the rows of `slots` of an
    org hold under `FILL_STARTED_AT`, in milliseconds, on ClickHouse's clock; `<of>`
    stands for a narrower scope. A row with no fill start waits nothing, and a fill start
    that cannot be read waits the whole limit."""
    limit_ms = limit_s * 1000
    named = ", ".join(f"'{s}'" for s in slots)
    return (
        "WITH parseDateTime64BestEffortOrNull("
        f"JSONExtractString(detail, '{FILL_STARTED_AT}'), 3, 'UTC') AS started "
        f"SELECT max(multiIf(NOT JSONHas(detail, '{FILL_STARTED_AT}'), 0, "
        f"started IS NULL, {limit_ms}, least({limit_ms}, greatest(0, {limit_ms} - "
        "dateDiff('millisecond', assumeNotNull(started), now64(3, 'UTC')))))) AS wait_ms "
        f"FROM {table} FINAL WHERE org = {{org:String}}<of> AND slot IN ({named})"
    )


class StateSql(NamedTuple):
    """The statements on one state table."""

    # The newest row of every slot of the org's namespaces: at most three per namespace
    # whose method was ever set. Each with its detail's `model` and `total`, which a
    # search reads of a coded copy (`slot_vectors`).
    state: str
    # The namespace's `method` row, newer than the one it holds. Its writer writes a
    # `reset` of the namespace before a row that says `hnsw`.
    write_method: str
    # One `method` row for each listed namespace of the org that holds none, with the
    # bound value and detail.
    write_unset_methods: str
    # One row for each namespace. Only an erasure's own request (it carries `drop`) is
    # written over a drop that is still to come: that erasure writes a later reset, and
    # its resume finds the namespace by the row left here.
    write_reset: str
    # Every namespace of the deployment with a build unit whose graph is asked for
    # (`asked_sql`): an embedding rebuild replaces every index at once. Not over a drop
    # that is still to come, as above.
    write_reset_every_index: str
    # The namespaces of the org whose newest reset is an erasure's with its drop to come.
    pending_drops: str
    # What is left of a fill statement's time limit since the newest fill start a
    # `build` or `clusters` row of these namespaces recorded (`FILL_SLOTS`), in
    # milliseconds, on ClickHouse's clock. A fill start that cannot be read waits the
    # whole limit.
    fill_wait: str
    # The same over every namespace of the org: a fill statement of a namespace that
    # holds no row of an erased user yet may have read that user's rows.
    fill_wait_org: str
    # One row per namespace that holds a state row: the newest row of each slot, the
    # graph table its graph slot names (`placed`), and every age the build decides on,
    # computed from ClickHouse's own clock. Of every
    # namespace of the deployment (the build is one worker for every org), of one, of
    # every namespace of one org (what a search reads before it trusts an index), and of
    # the bound (org, namespace) pairs (`_PAIRS`).
    build_states: str
    build_state: str
    org_build_states: str
    pairs_build_states: str
    # `build_states` of the build a process below `IndexSpec.scopes_migration` runs, which
    # fills each namespace whole under the namespace-wide rows: one row of scope '' per
    # namespace of the deployment (`budget_states`).
    whole_build_states: str
    # What the `ivf` build of the spec's coded copy reads (`copy_states`): of a spec with
    # scopes, one row of scope '' per namespace under its namespace-wide rows, its method
    # `ivf` while a scope's is (`_copy_state_sql`), of the deployment and of one
    # namespace; of any other spec, `build_states` and `build_state`.
    copy_states: str
    copy_state: str
    # The graph bytes the builds recorded for the indexes a search may load (of a
    # build unit whose graph is asked for, ready, or ready once and catching up, and the
    # graph a build or a move to another method keeps serving), summed over the
    # deployment, over the org `{org}` and over its namespace `{ns}`, or that namespace's
    # `{scope}` of a spec with scopes: a caller that weighs the memory budget reads three
    # sums and no namespace's row. `graph_bytes_held_whole` adds, of a spec with scopes,
    # each namespace's whole build as a unit of scope '', for a read while a process
    # below `IndexSpec.scopes_migration` is live (`whole_builds_live`); it is
    # `graph_bytes_held` of a spec with no scopes.
    graph_bytes_held: str
    graph_bytes_held_whole: str
    # A `build` row, in the layers of `write_layered_sql`.
    write_build: str
    # A `purge` row of the namespace, newer than the one it holds: the slot has one row
    # a namespace, so the request is the newest one.
    write_purge: str
    # A `purge_due` row of the namespace, newer than the one it holds, whose `detail`
    # holds `due_at`: the window's length from now, or `due_by` or the held row's
    # `due_at` still to come when sooner, on ClickHouse's clock, so a writer that read
    # the state before another wrote a sooner close never pushes that window later.
    write_purge_due: str
    # The graph slot of every namespace of the deployment that holds one
    # (`IndexSpec.graph_slot`), and the namespace's row of it, newer than the one it
    # holds.
    graph_slots: str
    write_graph_slot: str


def _build_fields(of: Callable[[str], str], reset_reason: str, placed: str = "") -> str:
    """The build state's columns read from a unit's `build`, `purge` and `purge_due`
    rows, `of(kind)` testing a row for each, with the newest reset's reason,
    `reset_reason`, among them, and the graph table the graph slot names, `placed`,
    where the read gives one."""
    build, purge, purge_due = of(BUILD), of(PURGE), of(PURGE_DUE)
    return (
        f"anyIf(value, {build}) AS build, "
        f"anyIf(detail, {build}) AS build_detail, "
        f"anyIf(age_ms, {build}) AS build_age_ms, "
        f"anyIf(written_at, {build}) AS build_written_at, "
        + (f"{placed} AS placed, " if placed else "")
        + f"{reset_reason} AS reset_reason, "
        f"if(countIf({purge}) > 0, anyIf(age_ms, {purge}), NULL) "
        "AS purge_age_ms, "
        f"if(countIf({purge_due}) > 0, anyIf(age_ms, {purge_due}), NULL) "
        "AS purge_due_age_ms, "
        f"anyIf({age_ms_sql('due_at')}, {purge_due}) AS purge_due_past_ms, "
        + ", ".join(f"anyIf({age_ms_sql(key)}, {build}) AS {key}_age_ms" for key in BUILD_TIMES)
    )


_AGED = (
    "SELECT org, namespace, slot, value, detail, written_at, "
    "dateDiff('millisecond', written_at, now64(3)) AS age_ms"
)


def _placed_sql(spec: IndexSpec) -> str:
    """The value of a namespace's graph slot (`IndexSpec.graph_slot`) over its rows."""
    return f"anyIf(value, slot = '{spec.graph_slot}')"


def _unit_kinds_sql(spec: IndexSpec, own: Sequence[str], shared: Sequence[str]) -> str:
    """The columns that file a row, repeated for each scope of a spec with scopes
    (`scope`), under that scope's build unit: `kind`, the slot kind the unit reads it as
    (`domain.unit_slot`), of its own rows of the kinds `own` and the namespace's of
    `shared`, '' for a row that is none of its; and `preferred`, the rank of a `method`
    row: its own row with a value, the namespace's, its own row with none."""
    mine = ", ".join(
        f"slot = concat('{scope_prefix(kind, spec.scope_class)}', scope), '{kind}'" for kind in own
    )
    return (
        f"multiIf({mine}, {slot_is(shared)}, slot, '') AS kind, "
        f"if(slot = '{METHOD}', 1, if(value != '', 2, 0)) AS preferred"
    )


def build_state_sql(spec: IndexSpec) -> str:
    """One row per build unit that holds a state row, of the spec's state table: the
    newest row of each slot it reads, and every age the build decides on, computed from
    ClickHouse's own clock; `<where>` stands for a narrower scope. A namespace is one
    unit, under its slots (`IndexSpec.slot`). Of a spec with scopes (`IndexSpec.scopes`)
    each scope is one, under `scope`: the inner read repeats each row for each scope, as
    the slot kind the unit reads it as (`_unit_kinds_sql`), its own `method`, `build`
    and `reset` rows and the namespace's `method`, `reset`, `purge` and `purge_due`;
    another scope's row and the bare `build` row are none of its. Its method is its own
    row's unless that is empty, else the namespace's; its reset is the newer of its own
    and the namespace's, an erasure's drop to come being the namespace's. A unit of a
    namespace reads the graph table its graph slot names (`placed`); a scope's reads none,
    its index having one graph table. An index that follows scopes reads them as
    `_following_state_sql` says."""
    t = spec.state_table
    if spec.follows:
        return _following_state_sql(spec)
    if not spec.scopes:
        return (
            "SELECT org, namespace, "
            f"anyIf(value, slot = '{METHOD}') AS method, "
            f"anyIf(age_ms, slot = '{METHOD}') AS method_age_ms, "
            f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{RESET}') AS reset, "
            f"anyIf({_PENDING_DETAIL}, slot = '{RESET}') AS reset_pending, "
            + _build_fields(
                lambda kind: f"slot = '{spec.slot(kind)}'",
                f"anyIf(JSONExtractString(detail, 'reason'), slot = '{RESET}')",
                _placed_sql(spec),
            )
            + f" FROM ({_AGED} FROM {t} FINAL<where>) "
            "GROUP BY org, namespace ORDER BY org, namespace"
        )
    scopes = ", ".join(f"'{scope}'" for scope in spec.scopes)
    return (
        "SELECT org, namespace, scope, "
        f"argMaxIf(value, preferred, kind = '{METHOD}') AS method, "
        f"argMaxIf(age_ms, preferred, kind = '{METHOD}') AS method_age_ms, "
        f"maxIf(toUnixTimestamp64Milli(written_at), kind = '{RESET}') AS reset, "
        f"maxIf({_PENDING_DETAIL}, kind = '{RESET}') AS reset_pending, "
        + _build_fields(
            lambda kind: f"kind = '{kind}'",
            f"argMaxIf(JSONExtractString(detail, 'reason'), written_at, kind = '{RESET}')",
        )
        + " FROM (SELECT *, "
        + _unit_kinds_sql(spec, (METHOD, RESET, BUILD), (METHOD, RESET, PURGE, PURGE_DUE))
        + f" FROM ({_AGED}, arrayJoin([{scopes}]) AS scope FROM {t} FINAL<where>)) "
        "WHERE kind != '' GROUP BY org, namespace, scope ORDER BY org, namespace, scope"
    )


def _scope_methods_sql(spec: IndexSpec, scopes: Sequence[str]) -> list[str]:
    """The method of each of `scopes` over a namespace's rows: its own `method` row
    unless it is empty, else the namespace's."""
    bare = f"anyIf(value, slot = '{METHOD}')"
    return [
        f"if({own} != '', {own}, {bare})"
        for own in (f"anyIf(value, slot = '{unit_slot(spec, METHOD, s)}')" for s in scopes)
    ]


def _followed_method_sql(spec: IndexSpec) -> str:
    """The method of an index that follows scopes, over a namespace's rows
    (`domain.follows_method`): `hnsw` while a followed scope's method is, each one's own
    `method` row unless it is empty, else the namespace's; else `ivf` while one's is;
    else the first that names one."""
    each = _scope_methods_sql(spec, spec.follows)
    firsts = ", ".join(f"{m} != '', {m}" for m in each)
    held = ", ".join(each)
    return (
        f"multiIf(has([{held}], '{HNSW}'), '{HNSW}', has([{held}], '{IVF}'), '{IVF}', {firsts}, '')"
    )


def _following_state_sql(spec: IndexSpec) -> str:
    """`build_state_sql` of an index that follows scopes (`IndexSpec.follows`), one row per
    namespace: its method is `_followed_method_sql`'s, as old as the newest `method` row
    it reads; its reset is the newer of the namespace's and its own
    (`IndexSpec.own_reset`), an erasure's drop to come being the namespace's; its
    `build` and purge rows are its own (`IndexSpec.slot`)."""
    t = spec.state_table
    resets, methods = slot_is(unit_slots(spec, RESET)), slot_is(unit_slots(spec, METHOD))
    return (
        f"SELECT org, namespace, {_followed_method_sql(spec)} AS method, "
        f"minIf(age_ms, {methods}) AS method_age_ms, "
        f"maxIf(toUnixTimestamp64Milli(written_at), {resets}) AS reset, "
        f"maxIf({_PENDING_DETAIL}, {resets}) AS reset_pending, "
        + _build_fields(
            lambda kind: f"slot = '{spec.slot(kind)}'",
            f"argMaxIf(JSONExtractString(detail, 'reason'), written_at, {resets})",
            _placed_sql(spec),
        )
        + f" FROM ({_AGED} FROM {t} FINAL<where>) "
        "GROUP BY org, namespace ORDER BY org, namespace"
    )


def _copy_state_sql(spec: IndexSpec) -> str:
    """`build_state_sql` of the `ivf` build of a spec with scopes (`IndexSpec.scopes`),
    whose one coded copy holds every scope's rows (`methods.build_scope`): one row of
    scope '' per namespace, under the namespace's own `build`, `reset`, `purge` and
    `purge_due` rows (`IndexSpec.slot`), its method `ivf` while a scope's is
    (`domain.asks_clusters`), else '', as old as the newest `method` row it reads. A
    scope's own reset builds its graph alone: the copy reads the namespace's."""
    t = spec.state_table
    held = ", ".join(_scope_methods_sql(spec, spec.scopes))
    return (
        f"SELECT org, namespace, if(has([{held}], '{IVF}'), '{IVF}', '') AS method, "
        f"minIf(age_ms, {slot_is(unit_slots(spec, METHOD))}) AS method_age_ms, "
        f"anyIf(toUnixTimestamp64Milli(written_at), slot = '{RESET}') AS reset, "
        f"anyIf({_PENDING_DETAIL}, slot = '{RESET}') AS reset_pending, "
        + _build_fields(
            lambda kind: f"slot = '{spec.slot(kind)}'",
            f"anyIf(JSONExtractString(detail, 'reason'), slot = '{RESET}')",
            _placed_sql(spec),
        )
        + f" FROM ({_AGED} FROM {t} FINAL<where>) "
        "GROUP BY org, namespace ORDER BY org, namespace"
    )


def _whole_build_state_sql(spec: IndexSpec) -> str:
    """`build_state_sql` of the build that fills the spec's namespaces whole under the
    namespace-wide rows, one row of scope '' per namespace: a process below
    `IndexSpec.scopes_migration` runs it. The spec's own for a spec with no scopes."""
    return build_state_sql(replace(spec, scopes=()))


def _units_sql(spec: IndexSpec, *, whole: bool = False) -> str:
    """One row per build unit of a spec with scopes or one that follows them, of its
    `method`, whether it reads a reset (`reset`), and its own `build` row's value and
    detail (`build`, `build_detail`), each as `build_state_sql` reads it; with `whole`,
    each namespace's whole build beside them, its namespace-wide rows, as a unit of
    scope ''."""
    t = spec.state_table
    if spec.follows:
        build = spec.slot(BUILD)
        resets = unit_slots(spec, RESET)
        return (
            f"SELECT org, namespace, '' AS scope, {_followed_method_sql(spec)} AS method, "
            f"countIf({slot_is(resets)}) > 0 AS reset, anyIf(value, slot = '{build}') AS build, "
            f"anyIf(detail, slot = '{build}') AS build_detail FROM {t} FINAL "
            f"WHERE {slot_is((*unit_slots(spec, METHOD), *resets, build))} GROUP BY org, namespace"
        )
    scopes = ", ".join(f"'{scope}'" for scope in spec.scopes)
    # Every `method` and `reset` row of a namespace and each scope's `build` row.
    read = slot_is(
        (
            *unit_slots(spec, METHOD),
            *unit_slots(spec, RESET),
            *(unit_slot(spec, BUILD, scope) for scope in spec.scopes),
        )
    )
    units = (
        "SELECT org, namespace, scope, "
        f"argMaxIf(value, preferred, kind = '{METHOD}') AS method, "
        f"countIf(kind = '{RESET}') > 0 AS reset, "
        f"anyIf(value, kind = '{BUILD}') AS build, anyIf(detail, kind = '{BUILD}') AS build_detail "
        f"FROM (SELECT *, {_unit_kinds_sql(spec, (METHOD, RESET, BUILD), (METHOD, RESET))} "
        f"FROM (SELECT org, namespace, slot, value, detail, arrayJoin([{scopes}]) AS scope "
        f"FROM {t} FINAL WHERE {read})) "
        "WHERE kind != '' GROUP BY org, namespace, scope"
    )
    if whole:
        units += (
            " UNION ALL SELECT org, namespace, '' AS scope, "
            f"anyIf(value, slot = '{METHOD}') AS method, countIf(slot = '{RESET}') > 0 AS reset, "
            f"anyIf(value, slot = '{BUILD}') AS build, "
            f"anyIf(detail, slot = '{BUILD}') AS build_detail "
            f"FROM {t} FINAL WHERE {slot_is((METHOD, RESET, BUILD))} GROUP BY org, namespace"
        )
    return units


_UNIT_ASKS = _asks_graph_sql("method", "reset", _graph_build_sql("build", "build_detail"))


def asked_sql(spec: IndexSpec) -> str:
    """The org and namespace of every namespace of the spec's state table with a build
    unit whose graph is asked for (`domain.asks_graph`): its method says `hnsw`, or it
    holds no override, a reset it reads and a graph's build in its own `build` row, each
    read as `build_state_sql` reads it (`_units_sql`). Each namespace once."""
    t = spec.state_table
    if spec.scopes or spec.follows:
        return f"SELECT DISTINCT org, namespace FROM ({_units_sql(spec)}) WHERE {_UNIT_ASKS}"
    build = spec.slot(BUILD)
    return (
        f"SELECT org, namespace FROM {t} FINAL "
        f"WHERE slot IN ('{METHOD}', '{RESET}', '{build}') GROUP BY org, namespace "
        f"HAVING countIf(slot = '{METHOD}' AND value = '{HNSW}') > 0 "
        f"OR (countIf(slot = '{METHOD}' AND value NOT IN ('', '{DEFAULT}')) = 0 "
        f"AND countIf(slot = '{RESET}') > 0 AND countIf(slot = '{build}' AND {_GRAPH_BUILD}) > 0)"
    )


def _graph_bytes_held_sql(spec: IndexSpec, *, whole: bool = False) -> str:
    """`StateSql.graph_bytes_held`, and `graph_bytes_held_whole` with `whole`: the graph
    of a unit whose graph is asked for (`asked_sql`), and the one a build or a move keeps
    serving. Of a spec with scopes, each unit read as `_units_sql` reads it, the unit's
    own sum under `namespace_bytes`; with `whole`, each namespace's whole build as a unit
    of scope '' beside them."""
    t = spec.state_table
    sums = "SELECT sum(bytes) AS deployment, sumIf(bytes, org = {org:String}) AS org_bytes, "
    build = spec.slot(BUILD)
    if not spec.scopes:
        return (
            sums
            + "sumIf(bytes, org = {org:String} AND namespace = {ns:String}) AS namespace_bytes "
            f"FROM (SELECT org, namespace, if({_KEEPS_OLD_GRAPH}, "
            f"JSONExtractUInt(detail, '{GRAPH}', '{GRAPH_BYTES}'), "
            f"JSONExtractUInt(detail, '{GRAPH_BYTES}')) AS bytes "
            f"FROM {t} FINAL "
            f"WHERE slot = '{build}' AND (value = '{READY}' OR JSONHas(detail, '{READY_AT}') "
            f"OR {_KEEPS_OLD_GRAPH}) "
            f"AND ({_KEEPS_OLD_GRAPH} OR (org, namespace) IN ({asked_sql(spec)})))"
        )
    keeps = _keeps_old_graph_sql("build", "build_detail")
    return (
        sums + "sumIf(bytes, org = {org:String} AND namespace = {ns:String} AND scope = "
        "{scope:String}) AS namespace_bytes "
        f"FROM (SELECT org, namespace, scope, if({keeps}, "
        f"JSONExtractUInt(build_detail, '{GRAPH}', '{GRAPH_BYTES}'), "
        f"JSONExtractUInt(build_detail, '{GRAPH_BYTES}')) AS bytes "
        f"FROM ({_units_sql(spec, whole=whole)}) "
        f"WHERE (build = '{READY}' OR JSONHas(build_detail, '{READY_AT}') OR {keeps}) "
        f"AND ({keeps} OR {_UNIT_ASKS}))"
    )


@functools.cache
def sql(spec: IndexSpec) -> StateSql:
    """The statements on the spec's state table."""
    t = spec.state_table
    build, purge, purge_due = spec.slot(BUILD), spec.slot(PURGE), spec.slot(PURGE_DUE)
    fill_wait = fill_wait_sql(t, slots=fill_slots(spec), limit_s=FILL_TIME_LIMIT_SECONDS)
    build_state = build_state_sql(spec)
    copied = _copy_state_sql(spec) if spec.scopes else build_state
    newest = (
        f"FROM (SELECT max(written_at) AS newest FROM {t} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND slot = '<slot>')"
    )
    return StateSql(
        state=(
            "SELECT namespace, slot, value, detail, JSONExtractString(detail, 'model') AS model, "
            f"JSONExtractUInt(detail, 'total') AS total, written_at FROM {t} FINAL "
            "WHERE org = {org:String}"
        ),
        write_method=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{METHOD}', {{value:String}}, '{{}}', "
            f"{{actor:String}}, {NEXT_VERSION} "
            f"FROM (SELECT max(written_at) AS newest FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{METHOD}')"
        ),
        write_unset_methods=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, ns, '{METHOD}', {{value:String}}, {{detail:String}}, "
            "{actor:String}, now64(3) FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) "
            f"WHERE ns NOT IN (SELECT namespace FROM {t} FINAL WHERE org = {{org:String}} "
            f"AND namespace IN {{ns:Array(String)}} AND slot = '{METHOD}')"
        ),
        write_reset=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, ns, '{RESET}', '', {{detail:String}}, {{actor:String}}, "
            f"{NEXT_VERSION} "
            "FROM (SELECT arrayJoin({ns:Array(String)}) AS ns) AS asked LEFT JOIN ("
            f"SELECT namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
            f"FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace IN {{ns:Array(String)}} AND slot = '{RESET}'"
            ") AS held ON held.namespace = asked.ns "
            "WHERE JSONHas({detail:String}, 'drop') OR NOT pending"
        ),
        write_reset_every_index=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT indexed.org, indexed.namespace, '{RESET}', '', {{detail:String}}, "
            f"{{actor:String}}, {NEXT_VERSION} "
            f"FROM ({asked_sql(spec)}) AS indexed LEFT JOIN ("
            f"SELECT org, namespace, written_at AS newest, {_PENDING_DETAIL} AS pending "
            f"FROM {t} FINAL WHERE slot = '{RESET}'"
            ") AS held ON held.org = indexed.org AND held.namespace = indexed.namespace "
            "WHERE NOT pending"
        ),
        pending_drops=(
            f"SELECT namespace FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND {_DROP_PENDING} ORDER BY namespace"
        ),
        fill_wait=fill_wait.replace("<of>", " AND namespace IN {ns:Array(String)}"),
        fill_wait_org=fill_wait.replace("<of>", ""),
        build_states=build_state.replace("<where>", ""),
        build_state=build_state.replace(
            "<where>", " WHERE org = {org:String} AND namespace = {ns:String}"
        ),
        org_build_states=build_state.replace("<where>", " WHERE org = {org:String}"),
        pairs_build_states=build_state.replace("<where>", f" WHERE {_PAIRS}"),
        whole_build_states=_whole_build_state_sql(spec).replace("<where>", ""),
        copy_states=copied.replace("<where>", ""),
        copy_state=copied.replace(
            "<where>", " WHERE org = {org:String} AND namespace = {ns:String}"
        ),
        graph_bytes_held=_graph_bytes_held_sql(spec),
        graph_bytes_held_whole=_graph_bytes_held_sql(spec, whole=True),
        write_build=write_layered_sql(t, build),
        write_purge=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{purge}', '', {{detail:String}}, "
            f"{{actor:String}}, {NEXT_VERSION} " + newest.replace("<slot>", purge)
        ),
        write_purge_due=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{purge_due}', '', "
            f"toJSONString(map('due_at', toString(least({_WINDOW_END}, "
            f"ifNull({{due_by:Nullable(DateTime64(3, 'UTC'))}}, {_WINDOW_END}), "
            f"if(held_due > now64(3, 'UTC'), assumeNotNull(held_due), {_WINDOW_END}))))), "
            f"{{actor:String}}, {NEXT_VERSION} "
            "FROM (SELECT max(written_at) AS newest, parseDateTime64BestEffortOrNull("
            "JSONExtractString(argMax(detail, written_at), 'due_at'), 3, 'UTC') AS held_due "
            f"FROM {t} FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND slot = '{purge_due}')"
        ),
        graph_slots=(
            f"SELECT org, namespace, value FROM {t} FINAL WHERE slot = '{spec.graph_slot}' "
            "ORDER BY org, namespace"
        ),
        write_graph_slot=(
            f"INSERT INTO {t} {_STATE_COLUMNS} "
            f"SELECT {{org:String}}, {{ns:String}}, '{spec.graph_slot}', {{value:String}}, "
            f"'{{}}', {{actor:String}}, {NEXT_VERSION} " + newest.replace("<slot>", spec.graph_slot)
        ),
    )


def in_postgres(spec: IndexSpec) -> bool:
    """Whether the spec's state is Postgres's: the document index's under the Postgres
    authority. Decided in the process, before any statement."""
    return spec.state_in_postgres and pg.enabled()


# --- The statements ---


async def read_state(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest row of every slot of the org's namespaces, each with the `model` and
    `total` of its detail; from Postgres, each one's namespace, slot, value, the `reason`,
    `model` and `total` of its detail, whether it serves a graph beside a build
    (`keeps_old_graph`), the `target` and `serving` of a move (`row_move`), whether it is
    a graph's build (`graph_build`), whether it keeps a graph serving until its clusters
    verify (`graph_kept`) and the discovery's `waiting` and `over_budget` lists."""
    if in_postgres(spec):
        return await pg_state.read_state(org)
    return await (ch or _default_client()).query_all(sql(spec).state, params={"org": org})


async def declared_index(spec: IndexSpec, *, ch: _CHClient | None = None) -> tuple[int, str]:
    """The vector width and the quantization the index of the spec's index table is
    declared for; (0, '') when the table holds no such index."""
    row = await (ch or _default_client()).query_one(
        vector_index_ddl.DECLARED,
        {"table": spec.index_name, "name": vector_index_ddl.INDEX_NAME},
    )
    if row is None:
        return 0, ""
    type_full = str(row["type_full"])
    return (
        vector_index_ddl.declared_width(type_full),
        vector_index_ddl.declared_quantization(type_full),
    )


async def declared_width(spec: IndexSpec, *, ch: _CHClient | None = None) -> int:
    """The vector width the index of the spec's index table is declared for; 0 when the
    table holds no such index."""
    width, _ = await declared_index(spec, ch=ch)
    return width


async def write_reset(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """One `reset` row for each namespace, newer than the reset the namespace holds."""
    if not namespaces:
        return
    if in_postgres(spec):
        await pg_state.write_reset(org, namespaces, detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_reset,
        params={"org": org, "ns": list(namespaces), "detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


@functools.cache
def _scope_reset_sql(spec: IndexSpec, scope: str, followers: tuple[str, ...] = ()) -> str:
    """A `reset` row of a scope's build unit, newer than both resets the unit reads, the
    namespace's and its own (`build_state_sql`): a namespace-wide reset written with a
    clock ahead of this replica's would otherwise stay the unit's newest. With
    `followers`, the same row in the same statement for each of those scopes, the own
    `reset` of an index that follows the spec's scopes (`IndexSpec.own_reset`)."""
    t = spec.state_table
    own = tuple(unit_slot(spec, RESET, s) for s in (scope, *followers))
    literals = ", ".join(f"'{slot}'" for slot in own)
    written = literals if not followers else f"arrayJoin([{literals}])"
    return (
        f"INSERT INTO {t} {_STATE_COLUMNS} "
        f"SELECT {{org:String}}, {{ns:String}}, {written}, '', {{detail:String}}, "
        f"{{actor:String}}, {NEXT_VERSION} "
        f"FROM (SELECT max(written_at) AS newest FROM {t} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {slot_is((RESET, *own))})"
    )


async def write_scope_reset(
    spec: IndexSpec,
    org: str,
    namespace: str,
    scope: str,
    reason: str,
    *,
    followers: Sequence[str] = (),
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """Ask for a scope's build unit (`IndexSpec.scopes`) to be built again from an empty
    partition: a `reset` row of its own, newer than every reset it reads
    (`_scope_reset_sql`); and with `followers` the graph of each of those scopes, whose
    index follows the spec's scopes (`IndexSpec.own_reset`). None for a derived shadow
    (`_refuse_shadow`)."""
    _refuse_shadow(namespace)
    if scope not in spec.scopes:
        raise ValueError(f"{spec.index_name} has no build unit of scope {scope!r}")
    await (ch or _default_client()).execute(
        _scope_reset_sql(spec, scope, tuple(followers)),
        params={
            "org": org,
            "ns": namespace,
            "detail": json.dumps({"reason": reason}),
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


async def write_reset_every_index(
    spec: IndexSpec, *, detail: str, actor: str, ch: _CHClient | None = None
) -> None:
    """One `reset` row for every namespace of the deployment with a build unit whose
    graph is asked for (`asked_sql`)."""
    if in_postgres(spec):
        await pg_state.write_reset_every_index(detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_reset_every_index,
        params={"detail": detail, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def read_pending_drops(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come."""
    if in_postgres(spec):
        return await pg_state.pending_drops(org)
    rows = await (ch or _default_client()).query_all(sql(spec).pending_drops, params={"org": org})
    return [str(r["namespace"]) for r in rows]


@functools.cache
def unit_fill_wait_sql(spec: IndexSpec, scope: str) -> str:
    """`StateSql.fill_wait` of one scope's build unit: the fill starts of its own `build`
    row and of the namespace's, under which a process that builds the namespace whole
    fills the scope's partitions too; not another scope's, nor the namespace's while it
    is the `ivf` build's (`detail.method`), whose fills write none of its partitions and
    stamp a fill start at every batch. An erasure's drop waits for those too
    (`StateSql.fill_wait`, `StateSql.fill_wait_org`)."""
    whole = spec.slot(BUILD)
    clusters = f"slot = '{whole}' AND JSONExtractString(detail, 'method') = '{IVF}'"
    return fill_wait_sql(
        spec.state_table,
        slots=(whole, unit_slot(spec, BUILD, scope)),
        limit_s=FILL_TIME_LIMIT_SECONDS,
    ).replace("<of>", f" AND namespace IN {{ns:Array(String)}} AND NOT ({clusters})")


async def read_fill_wait(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str] | None,
    *,
    scope: str = "",
    ch: _CHClient | None = None,
) -> float:
    """How long until no fill statement of these namespaces' builds can still commit,
    or of every namespace of the org for None, or of their `scope`'s build unit alone
    (`unit_fill_wait_sql`); 0.0 with no `build` or `clusters` row (`fill_slots`) or none
    that filled inside the limit."""
    if in_postgres(spec):
        return await pg_state.fill_wait_seconds(
            org, namespaces, slots=fill_slots(spec), limit_s=FILL_TIME_LIMIT_SECONDS
        )
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    if namespaces is None:
        statement = sql(spec).fill_wait_org
    elif not namespaces:
        return 0.0
    else:
        statement = unit_fill_wait_sql(spec, scope) if scope else sql(spec).fill_wait
        params["ns"] = list(namespaces)
    row = await client.query_one(statement, params=params)
    return int((row or {}).get("wait_ms") or 0) / 1000


class FillWait(NamedTuple):
    """A state slot whose rows record when each fill began, the limit a fill that began
    is waited out for, and the statements of what is left of it in some namespaces of an
    org and in every one (`slot_fill_wait_seconds`)."""

    spec: IndexSpec
    slot: str
    limit_s: int
    of_namespaces: str
    of_org: str


def slot_fill_wait(spec: IndexSpec, slot: str, limit_s: int = FILL_TIME_LIMIT_SECONDS) -> FillWait:
    """The wait for the fills the spec's `slot` rows record, and no other row's."""
    statement = fill_wait_sql(spec.state_table, slots=(slot,), limit_s=limit_s)
    return FillWait(
        spec,
        slot,
        limit_s,
        statement.replace("<of>", " AND namespace IN {ns:Array(String)}"),
        statement.replace("<of>", ""),
    )


async def slot_fill_wait_seconds(
    wait: FillWait, org: str, namespaces: Sequence[str] | None, *, ch: _CHClient | None = None
) -> float:
    """How long until no fill of `wait`'s slot in these namespaces, or in any namespace
    of the org for None, can still write: what is left of its limit since the newest
    fill start their rows hold, by the clock of the store that holds them (ClickHouse's
    read with sequential consistency). 0.0 with no such row or none that began inside
    the limit."""
    if namespaces is not None and not namespaces:
        return 0.0
    if in_postgres(wait.spec):
        return await pg_state.fill_wait_seconds(
            org, namespaces, slots=(wait.slot,), limit_s=wait.limit_s
        )
    params: dict[str, Any] = {"org": org}
    statement = wait.of_org
    if namespaces is not None:
        statement, params["ns"] = wait.of_namespaces, list(namespaces)
    with own_write_reads():
        row = await (ch or _default_client()).query_one(statement, params=params)
    return int((row or {}).get("wait_ms") or 0) / 1000


async def build_states(
    spec: IndexSpec,
    *,
    pairs: Sequence[tuple[str, str]] | None = None,
    ch: _CHClient | None = None,
) -> list[IndexState]:
    """What the state table holds for every build unit of the deployment, or of the
    (org, namespace) `pairs` alone, in one read: a pair that holds no row has no state.
    Postgres gives no state for a namespace that holds only postings rows, where
    ClickHouse gives one with every slot empty: nothing acts on such a state."""
    if pairs is not None and not pairs:
        return []
    if in_postgres(spec):
        states = await pg_state.build_states()
        if pairs is None:
            return states
        asked = set(pairs)
        return [s for s in states if (s.org, s.namespace) in asked]
    client = ch or _default_client()
    if pairs is None:
        rows = await client.query_all(sql(spec).build_states)
    else:
        rows = await client.query_all(sql(spec).pairs_build_states, params={"pairs": list(pairs)})
    return [index_state(row) for row in rows]


async def budget_states(spec: IndexSpec, *, ch: _CHClient | None = None) -> list[IndexState]:
    """What the budget weighs of the spec's builds: `build_states` and `budget_extras`.
    Never a build's turns: no unit of scope '' is one of a spec with scopes."""
    states = await build_states(spec, ch=ch)
    return states + await budget_extras(spec, states, ch=ch)


async def budget_extras(
    spec: IndexSpec, units: Sequence[IndexState], *, ch: _CHClient | None = None
) -> list[IndexState]:
    """What the budget weighs of the spec's builds beside its units' states (`units`,
    its `build_states`): while a process that builds the namespaces whole is live
    (`whole_builds_live`), that build of each namespace, as a unit of scope '', so the
    graph it loads and its build in flight count beside this build's units; once none
    is, the `ivf` builds of a spec with scopes (`clustered_states`), whose slots in
    flight count too."""
    if await whole_builds_live(spec):
        return await whole_build_states(spec, ch=ch)
    return await clustered_states(spec, units, ch=ch)


async def copy_states(spec: IndexSpec, *, ch: _CHClient | None = None) -> list[IndexState]:
    """What the `ivf` build of the spec's coded copy reads of every namespace of the
    deployment (`StateSql.copy_states`): of a spec with scopes, whose one copy holds
    every scope's rows, a unit of scope '' per namespace under its namespace-wide rows,
    whose method is `ivf` while a scope's is; of any other spec, `build_states`."""
    if not spec.scopes:
        return await build_states(spec, ch=ch)
    rows = await (ch or _default_client()).query_all(sql(spec).copy_states)
    return [index_state(row) for row in rows]


async def copy_state(
    spec: IndexSpec, org: str, namespace: str, *, ch: _CHClient | None = None
) -> IndexState:
    """`copy_states` of one namespace, read now; every slot empty when it holds no row."""
    if not spec.scopes:
        return await build_state(spec, org, namespace, ch=ch)
    rows = await (ch or _default_client()).query_all(
        sql(spec).copy_state, params={"org": org, "ns": namespace}
    )
    return index_state(rows[0] if rows else {"org": org, "namespace": namespace})


async def clustered_states(
    spec: IndexSpec, units: Sequence[IndexState], *, ch: _CHClient | None = None
) -> list[IndexState]:
    """The `ivf` builds of a spec with scopes (`copy_states`) whose method is `ivf`,
    which its units' states (`units`, its `build_states`) do not hold: the budget counts
    their slots in flight (`budget.in_flight`). A copy's method is `ivf` only while a
    scope's is, so none, and no read, while no unit's method is `ivf`, and of any other
    spec, whose units' states hold its `ivf` builds."""
    if not spec.scopes or not any(s.method == IVF for s in units):
        return []
    return [s for s in await copy_states(spec, ch=ch) if s.method == IVF]


async def whole_build_states(spec: IndexSpec, *, ch: _CHClient | None = None) -> list[IndexState]:
    """The build a process below `IndexSpec.scopes_migration` runs of each namespace of
    the deployment, under the namespace-wide rows, as a unit of scope ''
    (`StateSql.whole_build_states`); its `build` is '' where the namespace holds no
    namespace-wide `build` row."""
    rows = await (ch or _default_client()).query_all(sql(spec).whole_build_states)
    return [index_state(row) for row in rows]


async def build_state(
    spec: IndexSpec, org: str, namespace: str, scope: str = "", *, ch: _CHClient | None = None
) -> IndexState:
    """What the state table holds for one build unit now, the namespace or its `scope`;
    every slot empty when it holds no row of it. A scope that is no build unit of a spec
    with scopes, the namespace-wide '' included, is refused: no build reads its rows."""
    if spec.scopes and scope not in spec.scopes:
        raise ValueError(f"{spec.index_name} has no build unit of scope {scope!r}")
    if in_postgres(spec):
        return await pg_state.build_state(org, namespace)
    units = await namespace_units(spec, org, namespace, ch=ch)
    return units.get(scope) or index_state({"org": org, "namespace": namespace, "scope": scope})


async def namespace_units(
    spec: IndexSpec, org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, IndexState]:
    """What the state table holds now for each build unit of the namespace, by scope:
    '' for a spec with no scopes, else each of `IndexSpec.scopes`, every slot empty for
    a unit that holds no row. One read."""
    if in_postgres(spec):
        return {"": await pg_state.build_state(org, namespace)}
    rows = await (ch or _default_client()).query_all(
        sql(spec).build_state, params={"org": org, "ns": namespace}
    )
    held = {str(r.get("scope") or ""): r for r in rows}
    return {
        scope: index_state(held.get(scope) or {"org": org, "namespace": namespace, "scope": scope})
        for scope in spec.scopes or ("",)
    }


async def fresh_build_state(
    spec: IndexSpec, org: str, namespace: str, scope: str = "", *, ch: _CHClient | None = None
) -> IndexState:
    """`build_state` read now, with sequential consistency, for a caller that writes
    what it read next: a row another replica wrote a moment ago is in it."""
    with own_write_reads():
        return await build_state(spec, org, namespace, scope, ch=ch)


async def org_build_states(
    spec: IndexSpec, org: str, *, ch: _CHClient | None = None
) -> list[IndexState]:
    """What the state table holds for every build unit of the org."""
    if in_postgres(spec):
        return await pg_state.org_build_states(org)
    rows = await (ch or _default_client()).query_all(
        sql(spec).org_build_states, params={"org": org}
    )
    return [index_state(row) for row in rows]


async def graph_bytes_held(
    spec: IndexSpec, org: str, namespace: str, scope: str = "", *, ch: _CHClient | None = None
) -> HeldBytes:
    """The graph bytes the builds recorded for the spec's indexes that a search may
    load (of a build unit whose graph is asked for, ready, or ready once and catching up,
    and the graph a build or a move to another method keeps serving):
    of the deployment, whose graphs of every org share ClickHouse's index cache, of
    `org`, and of its build unit `namespace`, or its `scope` of a spec with scopes. While
    a process that builds the namespaces whole is live (`whole_builds_live`), the
    graph each namespace's whole build keeps counts too, as a unit of scope ''."""
    if in_postgres(spec):
        return await pg_state.graph_bytes_held(org, namespace)
    statement, params = sql(spec).graph_bytes_held, {"org": org, "ns": namespace}
    if spec.scopes:
        params["scope"] = scope
        if await whole_builds_live(spec):
            statement = sql(spec).graph_bytes_held_whole
    row = await (ch or _default_client()).query_one(statement, params) or {}
    return HeldBytes(
        int(row.get("deployment") or 0),
        int(row.get("org_bytes") or 0),
        int(row.get("namespace_bytes") or 0),
    )


async def write_build(
    spec: IndexSpec,
    org: str,
    namespace: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
    scope: str = "",
    ch: _CHClient | None = None,
) -> None:
    """The build unit's `build` row, the namespace's or its `scope`'s
    (`domain.unit_slot`), newer than the one it holds: `detail`, over the times of the
    held row named in `keep`, with ClickHouse's clock under each key of `stamp`. A
    derived shadow keeps no index state (`_refuse_shadow`)."""
    _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_build(
            org, namespace, value, detail=detail, keep=keep, stamp=stamp, actor=actor
        )
        return
    statement = sql(spec).write_build
    if scope:
        statement = _write_slot_sql(spec.state_table, unit_slot(spec, BUILD, scope))
    await (ch or _default_client()).execute(
        statement,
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


async def write_method(
    spec: IndexSpec,
    org: str,
    namespace: str,
    value: str,
    *,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `method` row, newer than the one it holds; none for a derived
    shadow (`_refuse_shadow`)."""
    _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_method(org, namespace, value, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_method,
        params={"org": org, "ns": namespace, "value": value, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def write_unset_methods(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    value: str,
    *,
    detail: str,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """A `method` row saying `value` with `detail` for each of `namespaces` that holds
    none: a namespace whose method was ever set keeps it, a set that lands first
    included. The statement reads the held rows itself, with sequential consistency. None
    for a derived shadow (`_refuse_shadow`)."""
    for namespace in namespaces:
        _refuse_shadow(namespace)
    if not namespaces:
        return
    if in_postgres(spec):
        await pg_state.write_unset_methods(org, namespaces, value, detail=detail, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_unset_methods,
        params={
            "org": org,
            "ns": list(namespaces),
            "value": value,
            "detail": detail,
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )


async def read_slots(
    spec: IndexSpec,
    slots: Sequence[str],
    *,
    org: str | None = None,
    namespace: str | None = None,
    pairs: Sequence[tuple[str, str]] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The rows of `slots`, of the deployment, of one org or of one of its namespaces,
    or of the (org, namespace) `pairs` alone, read now: each one's org, namespace, slot,
    value, detail (a dict) and age in milliseconds on the store's clock."""
    if pairs is not None and not pairs:
        return []
    if in_postgres(spec):
        held, now_ms = await pg_state.read_slots(slots, org=org, namespace=namespace, pairs=pairs)
        return [
            {**r, "detail": detail_of(r["detail"]) or {}, "age_ms": now_ms - int(r["written_ms"])}
            for r in held
        ]
    read = read_slots_sql(spec.state_table)
    params: dict[str, Any] = {"slots": list(slots)}
    of = ""
    if org is not None:
        of, params["org"] = " AND org = {org:String}", org
    if namespace is not None:
        of, params["ns"] = of + " AND namespace = {ns:String}", namespace
    if pairs is not None:
        of, params["pairs"] = of + OF_PAIRS, list(pairs)
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(read.replace("<of>", of), params=params)
    return [{**r, "detail": detail_of(r["detail"]) or {}, "age_ms": int(r["age_ms"])} for r in rows]


async def models_holding(
    spec: IndexSpec, slot: str, value: str, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """The org, namespace and detail's `model` ('' with none) of every `slot` row of the
    deployment that holds `value`, read now: rows in one state, with nothing else of
    their detail."""
    if in_postgres(spec):
        rows = await pg_state.models_holding(slot, value)
    else:
        with own_write_reads():
            rows = await (ch or _default_client()).query_all(
                models_holding_sql(spec.state_table), params={"slot": slot, "value": value}
            )
    return [(str(r["org"]), str(r["namespace"]), str(r["model"] or "")) for r in rows]


async def slot_ages(
    spec: IndexSpec, slots: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The rows of `slots` across the deployment, read now, as `read_slots` reads them
    but with no detail: each one's org, namespace, slot, value and age in milliseconds
    on the store's clock, for a caller that asks only when each was written."""
    if in_postgres(spec):
        held, now_ms = await pg_state.slot_ages(slots)
        return [{**r, "age_ms": now_ms - int(r["written_ms"])} for r in held]
    read = read_slots_sql(spec.state_table, detail=False).replace("<of>", "")
    with own_write_reads():
        rows = await (ch or _default_client()).query_all(read, params={"slots": list(slots)})
    return [{**r, "age_ms": int(r["age_ms"])} for r in rows]


async def write_slot(
    spec: IndexSpec,
    org: str,
    namespace: str,
    slot: str,
    value: str,
    *,
    detail: str,
    keep: Sequence[str] = (),
    stamp: Sequence[str] = (),
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's `slot` row, newer than the one it holds, in the layers of
    `write_build`: an `ivf` build's `generation`, `copy` and `table` rows. A slot of
    the index's own (`vi.SLOTS`) has its own writer, and is refused here, and so is a
    derived shadow's row (`_refuse_shadow`) unless the write empties it, keeping and
    stamping nothing, as `clear_slots` does: a build that does not know shadows may have
    written one."""
    if value or detail != "{}" or keep or stamp:
        _refuse_shadow(namespace)
    if in_postgres(spec):
        await pg_state.write_slot(
            org, namespace, slot, value, detail=detail, keep=keep, stamp=stamp, actor=actor
        )
        return
    await (ch or _default_client()).execute(
        _write_slot_sql(spec.state_table, slot),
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


async def clear_slots(
    spec: IndexSpec, slots: Sequence[str], *, actor: str, ch: _CHClient | None = None
) -> None:
    """Empty every row of `slots` across the deployment, one newer row each (value ''
    and detail `{}`): each reads as no row."""
    held = await read_slots(spec, slots, ch=ch)
    for row in held:
        if row["value"] or row["detail"]:
            await write_slot(
                spec,
                str(row["org"]),
                str(row["namespace"]),
                str(row["slot"]),
                "",
                detail="{}",
                actor=actor,
                ch=ch,
            )


async def graph_slots(
    spec: IndexSpec, *, ch: _CHClient | None = None
) -> dict[tuple[str, str], str]:
    """The value of the graph slot (`IndexSpec.graph_slot`) of every namespace of the
    deployment that holds one, by (org, namespace): the graph table its index was
    placed in. A namespace with no row is absent; its index is in `spec.index_table`.
    Postgres's read reaches each through the namespace's `method` or `build` row, one of
    which every namespace whose index the build turns holds (`pg_state.GRAPH_SLOTS`)."""
    if in_postgres(spec):
        rows = await pg_state.graph_slots()
    else:
        rows = await (ch or _default_client()).query_all(sql(spec).graph_slots)
    return {(str(r["org"]), str(r["namespace"])): str(r["value"] or "") for r in rows}


async def write_graph_slot(
    spec: IndexSpec,
    org: str,
    namespace: str,
    table: str,
    *,
    actor: str,
    ch: _CHClient | None = None,
) -> None:
    """The namespace's graph slot row naming `table`, newer than the one it holds; none
    for a derived shadow (`_refuse_shadow`). Only the index build writes it, once, when
    it places a namespace's index (`server/core/vectors/index/placement.py`)."""
    _refuse_shadow(namespace)
    value = spec.checked_table(table)
    if in_postgres(spec):
        await pg_state.write_graph_slot(org, namespace, value, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_graph_slot,
        params={"org": org, "ns": namespace, "value": value, "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def write_report_slots(
    spec: IndexSpec, rows: Sequence[ReportSlot], *, actor: str, ch: _CHClient | None = None
) -> None:
    """The threshold watch's rows (`REPORT_KINDS`) of the classes whose slots the spec's
    state table holds, a plain insert each: one writer under its lease, so the insert's
    time orders them. ValueError for a slot of another kind, which only the writers above
    write."""
    if not rows:
        return
    if any(r.slot.split("/", 1)[0] not in REPORT_KINDS for r in rows):
        raise ValueError("the threshold watch writes only its own slots")
    if in_postgres(spec):
        await pg_state.write_report_slots(rows, actor=actor)
        return
    now = utc_now()
    await (ch or _default_client()).insert(
        spec.state_table,
        [
            {
                "org": r.org,
                "namespace": r.namespace,
                "slot": r.slot,
                "value": r.value,
                "detail": r.detail,
                "actor": actor,
                "written_at": now,
            }
            for r in rows
        ],
    )


def _refuse_shadow(namespace: str) -> None:
    """A derived shadow keeps no state under its own name, and its copy rows are its own:
    no index or cluster of its target's holds one of its rows, so none mixes into its
    target's. Its target holds what is kept of it under the scope `derived`
    (`methods.state_address`), its clusters' rows among them, which are trained within
    its label sets (`server/knowledge/app/shadow_clusters.py`)."""
    if naming.is_shadow(namespace):
        raise ValueError(f"no index state for a derived shadow: {quoted_name(namespace)}")


# --- The cached state of an org ---


class SlotVectors(NamedTuple):
    """What a state row's detail says of the vectors it covers: their model, and the
    `total` of their rows it records (a coded copy's; 0 for a row that records none)."""

    model: str
    total: int


class SlotValues(dict[tuple[str, str], str]):
    """The value of each `(namespace, slot)` of an org's state as this release reads it
    (`slot_value`), the `(namespace, slot)` of each row whose build keeps a graph serving
    (`serving_graphs`): a `build` row whose build keeps the graph it replaces serving
    (`domain.keeps_old_graph`), and a `clusters` row whose build keeps the namespace's
    graph serving until the clusters verify (`domain.keeps_graph`); of each `method` row
    the upgrade wrote (`by_upgrade`, `domain.by_upgrade`), the move each `build` row
    checks while the method it moves from serves (`moves`, `domain.row_move`), what each
    row's detail says of its vectors where it names their model (`vectors`: a coded
    copy's model and live rows), and of each `ready` `build` row an `ivf` build wrote
    under its namespace's current reset (`clustered`,
    `domain.clustered_reset`, `domain.reset_version`); the namespaces whose graph is asked
    for (`graphs`, `domain.graphs_of`), and those past the graph minimum the discovery's
    row lists with their back-fill unsettled (`waiting`) or their graph past the memory
    budget (`over_budget`, `domain.discovery_lists`). None parses the detail of another
    slot's row, but a `reset` row's that names an erasure's drop to come, read for a
    namespace with such a row."""

    def __init__(
        self,
        values: Mapping[tuple[str, str], str] | None = None,
        serving_graphs: Iterable[tuple[str, str]] = (),
        by_upgrade: Iterable[tuple[str, str]] = (),
        moves: Mapping[tuple[str, str], Move] | None = None,
        vectors: Mapping[tuple[str, str], SlotVectors] | None = None,
        *,
        clustered: Iterable[tuple[str, str]] = (),
        graphs: Iterable[str] = (),
        waiting: Iterable[str] = (),
        over_budget: Iterable[str] = (),
    ) -> None:
        super().__init__(values or {})
        self.serving_graphs = frozenset(serving_graphs)
        self.by_upgrade = frozenset(by_upgrade)
        self.moves: Mapping[tuple[str, str], Move] = moves or {}
        self.vectors: Mapping[tuple[str, str], SlotVectors] = vectors or {}
        self.clustered = frozenset(clustered)
        self.graphs = frozenset(graphs)
        self.waiting = frozenset(waiting)
        self.over_budget = frozenset(over_budget)

    @classmethod
    def of_rows(
        cls,
        rows: Sequence[Mapping[str, Any]],
        spec: IndexSpec | None = None,
        *,
        graphs: frozenset[str] | None = None,
    ) -> SlotValues:
        """The values of an org's state rows, as `read_state` returns them, of the build
        units of `spec` (`unit_slots`; None: one per namespace under the bare slots);
        `graphs` is `graphs_of(rows, spec).asked` when the caller holds it already."""
        builds = unit_slots(spec, BUILD) if spec else (BUILD,)
        keys = [(str(r.get("namespace") or ""), str(r.get("slot") or "")) for r in rows]
        keyed = list(zip(keys, rows, strict=True))
        moves = {
            key: move
            for key, row in keyed
            if row.get("value") in MOVE_HOLDING and (move := row_move(row)) is not None
        }
        resets = {key: row for key, row in keyed if key[1].split("/", 1)[0] == RESET}
        clustered = [
            key
            for key, row in keyed
            if (built := clustered_reset(row)) is not None and built == _unit_reset(resets, *key)
        ]
        listed = discovery_lists(rows)
        return cls(
            dict(zip(keys, map(slot_value, rows), strict=True)),
            (key for key, row in keyed if keeps_old_graph(row, builds) or keeps_graph(row)),
            (key for key, row in keyed if by_upgrade(row)),
            moves,
            {
                key: SlotVectors(str(model), int(row.get("total") or 0))
                for key, row in keyed
                if (model := row.get("model"))
            },
            clustered=clustered,
            graphs=graphs_of(rows, spec).asked if graphs is None else graphs,
            waiting=listed.waiting,
            over_budget=listed.over_budget,
        )


def _unit_reset(
    resets: Mapping[tuple[str, str], Mapping[str, Any]], namespace: str, build: str
) -> int | None:
    """The version of the reset the build unit whose `build` row is the slot `build`
    reads (`domain.reset_version`): the namespace's `reset`, or the newer of it and the
    unit's own (`reset/<class>/<scope>`, `IndexSpec.own_reset`) where the state holds
    one; None while the namespace's is an erasure's with its drop to come."""
    shared = reset_version(resets.get((namespace, RESET), {}))
    own = resets.get((namespace, RESET + build.removeprefix(BUILD)))
    if shared is None or own is None or build == BUILD:
        return shared
    mine = reset_version(own)
    return None if mine is None else max(shared, mine)


@dataclass(frozen=True)
class _State:
    """What one read of an org's state holds."""

    spec: IndexSpec
    rows: list[dict[str, Any]]
    indexed: frozenset[str]  # the namespaces whose index takes rows (`Graphs.indexed`)
    width: int  # the declared index's vector width; 0 with no such namespace or index
    # The namespaces with a build unit whose graph is asked for (`Graphs.asked`), as the
    # read found them; None has `values` find them in `rows`.
    asked: frozenset[str] | None = None

    @functools.cached_property
    def values(self) -> SlotValues:
        """The value of each `(namespace, slot)` as this release reads it
        (`SlotValues`), built at the first lookup of this read: a caller on a request's
        path asks for its own namespaces and walks no row of the org."""
        return SlotValues.of_rows(self.rows, self.spec, graphs=self.asked)

    @functools.cached_property
    def targets(self) -> dict[tuple[str, str], tuple[str, int]]:
        """The model and width each build unit takes index rows of (`build_targets`),
        built at the first write of this read."""
        return build_targets(self.rows, self.spec)

    @functools.cached_property
    def whole_targets(self) -> dict[tuple[str, str], tuple[str, int]]:
        """`targets` while a process that builds namespaces whole is live: a unit with
        none of its own takes the namespace-wide `build` row's (`build_targets`)."""
        return build_targets(self.rows, self.spec, whole=True)

    @functools.cached_property
    def by_namespace(self) -> dict[str, dict[str, str]]:
        """`values` by namespace, then slot, built at the first lookup of this read: a
        caller that walks one namespace's slots walks no other's."""
        out: dict[str, dict[str, str]] = {}
        for (namespace, slot), value in self.values.items():
            out.setdefault(namespace, {})[slot] = value
        return out

    @property
    def vectors(self) -> Mapping[tuple[str, str], SlotVectors]:
        """What each `(namespace, slot)` row's detail says of its vectors, where it names
        their model (`SlotValues.vectors`): both stores' reads select it beside the
        value."""
        return self.values.vectors

    @functools.cached_property
    def copied(self) -> Mapping[str, str]:
        """The graph table a write copies each namespace's index rows into
        (`domain.copy_tables`), built at the first write of this read."""
        return copy_tables_in(self.spec, self.rows) if self.indexed else {}


class Verified(NamedTuple):
    """What a search reads of an org's indexes, as one read found them."""

    states: dict[tuple[str, str], IndexState]  # by build unit: (namespace, scope)
    # Milliseconds since the newest beat of a process below the migration, and of one
    # below it or `DEFAULT_GRAPH_MIGRATION`, as the read of the fleet before this one
    # found them.
    below_age_ms: int
    default_age_ms: int
    read_at: float  # this process's monotonic clock, before the read began

    def indexed(self, namespace: str, scope: str = "") -> bool:
        """Whether the build unit's graph is asked for (`IndexState.asks_graph`): the
        namespace's, or its `scope`'s."""
        state = self.states.get((namespace, scope))
        return state is not None and state.asks_graph()

    def below_ms(self, state: IndexState) -> int:
        """The age of the newest beat of a process that writes no index row of the
        unit's graph (`IndexState.below_ms`)."""
        return state.below_ms(self.below_age_ms, self.default_age_ms)

    def refusal(self, namespace: str, scope: str = "", *, model: str, width: int) -> str:
        """Why a search of `model` at `width` may not read the index of a build unit
        whose graph is asked for now, or whose move to another method keeps its graph
        serving; '' when it may (`IndexState.refusal`)."""
        state = self.states[(namespace, scope)]
        return state.refusal(
            model=model,
            width=width,
            below_age_ms=self.below_ms(state),
            later_ms=int((time.monotonic() - self.read_at) * 1000),
        )


_cache: dict[tuple[IndexSpec, str], tuple[float, _State]] = {}
# How many times this process forgot each org's state, by its state table. A read begun
# before a `forget` keeps nothing, so it cannot cache rows from before a method set over
# newer ones.
_forgets: dict[tuple[str, str], int] = {}
# The fleet's newest beat below each spec's migration and below it or
# `DEFAULT_GRAPH_MIGRATION` (`instances.Below`), with when this process read them, and
# the state of each org read beside them.
_fleet: dict[IndexSpec, tuple[float, instances.Below]] = {}
_verified: dict[tuple[IndexSpec, str], Verified] = {}


def reset_cache() -> None:
    """Tests only."""
    _cache.clear()
    _forgets.clear()
    _fleet.clear()
    _verified.clear()


def forget(spec: IndexSpec, org: str) -> None:
    """Drop what this process holds of the org's state, for every index whose rows the
    spec's state table holds (memory's chunk index follows the memory scopes' rows): the
    process that changed a namespace's method reads the change at its next write and
    search, every other one within the cache period."""
    table = (spec.state_table, org)
    _forgets[table] = _forgets.get(table, 0) + 1
    for key in {*_cache, *_verified}:
        if (key[0].state_table, key[1]) == table:
            _cache.pop(key, None)
            _verified.pop(key, None)


async def _read(spec: IndexSpec, org: str, *, fresh: bool) -> _State:
    """One read of the org's state, kept for the cache period unless the process forgot
    the org's state meanwhile; the store's error when it cannot be read. It reads every
    namespace of the org, so it runs as the request's private work
    (`ch.uncounted_in_request`)."""
    now = time.monotonic()
    forgets = _forgets.get((spec.state_table, org))
    with uncounted_in_request():
        # A fresh read is of rows another replica may just have written or deleted.
        with own_write_reads() if fresh else nullcontext():
            rows = await read_state(spec, org)
        graphs = graphs_of(rows, spec)
        width = await declared_width(spec) if graphs.indexed else 0
    state = _State(spec, rows, graphs.indexed, width, graphs.asked)
    if _forgets.get((spec.state_table, org)) == forgets:
        _cache[(spec, org)] = (now + STATE_CACHE_SECONDS, state)
    return state


async def _state(spec: IndexSpec, org: str, *, fresh: bool = False) -> _State | None:
    """The org's state, from the cache unless `fresh`; None when it cannot be read."""
    hit = _cache.get((spec, org))
    if not fresh and hit is not None and hit[0] > time.monotonic():
        return hit[1]
    from server.core.ch import get_client

    if getattr(get_client(), "_client", "absent") is None:
        return None  # no connection yet: as unreadable as a failed read
    try:
        return await _read(spec, org, fresh=fresh)
    except Exception as e:  # noqa: BLE001 — an unreadable state is "no index", never an error
        log.warning(
            "vector index state unreadable for org %s; no index: %s",
            log_value(org),
            error_summary(e),
        )
        return None


async def state_rows(
    spec: IndexSpec, org: str, *, fresh: bool = False
) -> list[dict[str, Any]] | None:
    """The newest row of every slot of `org`'s namespaces; None when they cannot be
    read, which no caller may take for a state that turns an index on. `fresh` reads
    them now, for a caller that acts on a namespace having no index."""
    state = await _state(spec, org, fresh=fresh)
    return None if state is None else state.rows


async def slot_values(spec: IndexSpec, org: str) -> SlotValues | None:
    """The value of each `(namespace, slot)` of `org`'s state, built once for the read
    that is kept; None when the state cannot be read, which no caller may take for a
    state that turns anything on."""
    state = await _state(spec, org)
    return None if state is None else state.values


async def fresh_slot_values(spec: IndexSpec, org: str) -> SlotValues:
    """`slot_values` read now, with sequential consistency, for a caller that writes what
    it read next. A state that cannot be read raises the store's error, so a Postgres
    that did not answer is 503 POSTGRES_UNAVAILABLE."""
    return (await _read(spec, org, fresh=True)).values


async def namespace_slots(spec: IndexSpec, org: str, namespace: str) -> dict[str, str] | None:
    """The value of each slot of one namespace of `org`'s state, from the read
    `slot_values` keeps; None when the state cannot be read."""
    state = await _state(spec, org)
    return None if state is None else state.by_namespace.get(namespace, {})


async def slot_vectors(spec: IndexSpec, org: str) -> Mapping[tuple[str, str], SlotVectors] | None:
    """What the detail of each `(namespace, slot)` row of `org`'s state says of its
    vectors, where it names their model, from the read `slot_values` keeps; None when
    the state cannot be read."""
    state = await _state(spec, org)
    return None if state is None else state.vectors


async def copy_tables(spec: IndexSpec, org: str) -> Mapping[str, str]:
    """The graph table a write copies each namespace's index rows into, of the
    namespaces of `org` whose graph is asked for and whose build has begun, or whose
    move keeps its graph serving (`domain.copy_tables`); none when the state is
    unreadable or the index is turned off for the deployment."""
    if switched_off():
        return {}
    state = await _state(spec, org)
    return {} if state is None else state.copied


class IndexTargets(NamedTuple):
    """The model and width each build unit of an org, (namespace, scope), takes index rows
    of: `own` by its own `build` row (`_State.targets`), and `whole` also by the
    namespace-wide one where it has none (`_State.whole_targets`), for a write while a
    process that builds namespaces whole is live (`whole_builds_live`)."""

    own: dict[tuple[str, str], tuple[str, int]]
    whole: dict[tuple[str, str], tuple[str, int]]


async def index_targets(spec: IndexSpec, org: str) -> IndexTargets | None:
    """The index targets of `org`'s build units, worked out once for the read the cache
    keeps. None when the state is unreadable or no namespace's index takes rows, and when
    the index is turned off for the deployment, with no statement at all."""
    if switched_off():
        return None
    state = await _state(spec, org)
    if state is None or not state.indexed:
        return None
    # Only an index whose scopes once built whole reads the whole targets.
    return IndexTargets(
        state.targets, state.whole_targets if spec.scopes_migration else state.targets
    )


async def whole_builds_live(spec: IndexSpec) -> bool:
    """Whether a process that builds the spec's namespaces whole, one below
    `IndexSpec.scopes_migration`, is live, as the cached read of the fleet found it
    (`instances.fleet_state_cached`). Its graph then takes a write's rows
    (`IndexTargets.whole`) and counts in the budget (`budget_states`,
    `graph_bytes_held`). A fleet that cannot be read answers False, as the key leg's gate
    does: a stale namespace-wide `build` row would otherwise count once that process is
    gone. False, with no read, for a spec whose scopes always built apart."""
    if not spec.scopes_migration:
        return False
    return await instances.fleet_state_cached(spec.scopes_migration) is False


async def index_width(spec: IndexSpec, org: str) -> int:
    """The vector width an index row of `org` must have: the width the table's index
    is declared for. 0, which no vector has, when the state is unreadable, the table
    holds no index, no namespace of the org has one or the index is turned off for the
    deployment."""
    if switched_off():
        return 0
    state = await _state(spec, org)
    return 0 if state is None else state.width


async def verified_states(spec: IndexSpec, org: str) -> Verified | None:
    """The state of the org's indexes for a search; None when the state or the fleet
    cannot be read, which no caller may take for an index it may read. The fleet's
    beats are the deployment's, below the spec's migration and below it or
    `DEFAULT_GRAPH_MIGRATION`: one read of them serves every org and is kept
    `STATE_CACHE_SECONDS`, and each org's state is read once beside it and dropped with
    it, so no search decides on a state or a beat older than that period. The beats are
    read first and passed as they were read: their age is then the smaller beside a
    row's by the time between the two reads, so that time never makes a row look newer
    than a beat. Each read is timed from before it began, and the state is read with
    sequential consistency: a row written on another replica before the read is in it,
    which is what a drop that waits `SEARCH_HOLD_SECONDS` after such a row relies on.
    Both reads are the request's private work (`ch.uncounted_in_request`): they read every
    process sharing the store and every build unit of the org."""
    from server.core.ch import get_client

    try:
        now = time.monotonic()
        fleet = _fleet.get(spec)
        if fleet is None or now - fleet[0] >= STATE_CACHE_SECONDS:
            later = max(spec.migration, DEFAULT_GRAPH_MIGRATION)
            with uncounted_in_request():
                below = await instances.read_below_both(get_client(), spec.migration, later)
            fleet = _fleet[spec] = (now, below)
            for key in [key for key in _verified if key[0] == spec]:
                del _verified[key]
        hit = _verified.get((spec, org))
        if hit is not None:
            return hit
        now, forgets = time.monotonic(), _forgets.get((spec.state_table, org))
        with uncounted_in_request(), own_write_reads():
            states = await org_build_states(spec, org)
    except Exception as e:  # noqa: BLE001 — an unreadable state or fleet is "no index to read", never an error
        log.warning(
            "vector index state unreadable for org %s; searches scan: %s",
            log_value(org),
            error_summary(e),
        )
        return None
    beats = fleet[1]
    found = Verified(
        {(s.namespace, s.scope): s for s in states}, beats.age_ms, beats.later_age_ms, now
    )
    # A search that read the fleet again meanwhile keeps its own; a forget meanwhile, none.
    if _fleet.get(spec) is fleet and _forgets.get((spec.state_table, org)) == forgets:
        _verified[(spec, org)] = found
    return found


async def request_reset(
    spec: IndexSpec,
    org: str,
    namespaces: Sequence[str],
    reason: str,
    *,
    actor: str,
    drop: str = "",
    ch: _CHClient | None = None,
) -> None:
    """Ask for the index of each namespace to be built again from an empty partition.
    `drop` is an erasure's: whether its partition drop is still to come. A namespace
    with no index gets a row all the same: it counts only where a `method` row is, or
    beside the build row of a graph's build in a namespace with no override
    (`domain.asks_graph`), whose graph it then asks for again."""
    detail: dict[str, str] = {"reason": reason}
    if drop:
        detail["drop"] = drop
    await write_reset(
        spec, org, namespaces, detail=json.dumps(detail, sort_keys=True), actor=actor, ch=ch
    )


async def pending_drops(spec: IndexSpec, org: str) -> list[str]:
    """The org's namespaces whose newest reset is an erasure's with its drop to come:
    what a saga that stopped before its second reset left. An erasure drops the index
    of each, so the read is a decision read: a short answer would keep a graph."""
    with own_write_reads(), decision_reads():
        return await read_pending_drops(spec, org)


async def fill_wait_seconds(
    spec: IndexSpec, org: str, namespaces: Sequence[str] | None, scope: str = ""
) -> float:
    """How long a partition drop of these namespaces waits, or of their `scope`'s build
    unit alone, or an erasure's read of the org's whole index for None: what is left of
    a fill statement's time limit since the newest fill start their `build` and
    `clusters` rows hold (`fill_slots`), by the state store's clock. 0.0 when no build
    filled inside the limit."""
    with own_write_reads():
        return await read_fill_wait(spec, org, namespaces, scope=scope)


async def request_reset_every_index(
    spec: IndexSpec, reason: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for every index of the deployment to be built again."""
    await write_reset_every_index(spec, detail=json.dumps({"reason": reason}), actor=actor, ch=ch)


async def request_reset_every_clustered(
    spec: IndexSpec, reason: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for every `ivf` build of the deployment to begin again: one `reset` row for
    each namespace whose `ivf` build is asked for (`domain.asks_clusters`: a build unit
    reads `ivf`, by its own `method` row or the namespace's) and whose newest reset is
    no erasure's with its drop to come, as `request_reset_every_index` writes for
    `hnsw`. No read routes by the clusters of a class whose copy holds the rows of the
    namespaces with an `ivf` scope alone until the build is `ready` again
    (`domain.clustered_reset`)."""
    rows = await read_slots(spec, [*unit_slots(spec, METHOD), RESET], ch=ch)
    pending = {
        (r["org"], r["namespace"])
        for r in rows
        if r["slot"] == RESET and reset_pending(r["detail"])
    }
    values: dict[tuple[str, str], dict[tuple[str, str], str]] = {}
    for r in rows:
        key = (str(r["org"]), str(r["namespace"]))
        values.setdefault(key, {})[(key[1], str(r["slot"]))] = str(r["value"] or "")
    by_org: dict[str, list[str]] = {}
    for (org, namespace), of_ns in sorted(values.items()):
        if (org, namespace) not in pending and asks_clusters(spec, of_ns, namespace):
            by_org.setdefault(org, []).append(namespace)
    for org, namespaces in sorted(by_org.items()):
        await request_reset(spec, org, sorted(namespaces), reason, actor=actor, ch=ch)


async def _has_method(spec: IndexSpec, org: str, namespace: str) -> bool:
    """Whether a purge request of the namespace is written: the org's state gives the
    namespace a `method` row of any build unit (`unit_slots`) or a graph that is asked
    for (`domain.graphs_of`), or cannot be read. Any other namespace has no writer
    copying a row into an index, and a set or the build's discovery that later asks for
    its graph first writes a reset and a `queued` build row, whose build drops the
    partitions once every writer reads them. With every index turned off for the
    deployment only a `method` row that says `ivf` counts, for every spec, and an
    unreadable state still writes the request: memory's coded copies take that
    namespace's rows whatever the budget, and only their build, once the budget returns,
    deletes what they hold of removed rows, while every graph build drops its
    partitions. A documents namespace whose method is `ivf` gets the request it gets
    with the index on."""
    state = await _state(spec, org)
    if state is None:
        return True
    slots = unit_slots(spec, METHOD)
    methods = [
        r.get("value")
        for r in state.rows
        if r.get("namespace") == namespace and r.get("slot") in slots
    ]
    if switched_off():
        return IVF in methods
    return bool(methods) or namespace in state.indexed


async def request_restore_reset(spec: IndexSpec, *, actor: str) -> None:
    """Ask for every index of the deployment to be built again after a restore, over an
    erasure's pending drop too (`pg_state.WRITE_RESTORE_RESET`). Only a state Postgres holds
    is reset so: a ClickHouse-only restore rewinds the state with the partitions."""
    if not in_postgres(spec):
        raise ValueError("only a state Postgres holds is reset after a restore")
    await pg_state.write_restore_reset(detail=json.dumps({"reason": RESET_RESTORE}), actor=actor)


async def request_purge(
    spec: IndexSpec, org: str, namespace: str, *, actor: str, ch: _CHClient | None = None
) -> None:
    """Ask for the namespace's index to be built again at its next audit: a writer
    deleted source rows whose vector copies the index still holds. Nothing for a
    namespace the org's state gives no `method` row and no graph asked for: no writer
    copies a row into it; nor, while the index is turned off for the deployment, for one
    whose method is not `ivf`: the build then drops every partition (`_has_method`). An
    unreadable state writes the request. A derived shadow's is its build unit's under its
    target (`_purge_unit`). A failed write raises, so the caller's delete is not answered
    as done."""
    unit = await _purge_unit(spec, org, namespace)
    if unit is not None:
        await _write_purge(unit[0], org, unit[1], actor=actor, ch=ch)


async def _purge_unit(spec: IndexSpec, org: str, namespace: str) -> tuple[IndexSpec, str] | None:
    """The build unit and the namespace a purge request of the namespace is written
    under: its own where `_has_method` writes one; for a derived shadow, which no row is
    written under, its build unit under its target (`IndexSpec.shadow_unit`) where the
    target's derived `method` row says `ivf`, whatever the budget, as for a namespace
    whose method is `ivf`: no writer copies a shadow's rows under another method, and its
    build deletes the copy once the row says another. None where no request is written:
    no unit as above, or an index whose plane builds no shadow. An unreadable state
    writes the request."""
    if not naming.is_shadow(namespace):
        return (spec, namespace) if await _has_method(spec, org, namespace) else None
    if not spec.shadow_slots:
        return None
    target, method = naming.target_of(namespace), f"{METHOD}/{spec.shadow_slots}"
    state = await _state(spec, org)
    if state is not None and not any(
        r.get("namespace") == target and r.get("slot") == method and r.get("value") == IVF
        for r in state.rows
    ):
        return None
    return spec.shadow_unit, target


async def _write_purge(
    spec: IndexSpec, org: str, namespace: str, *, actor: str, ch: _CHClient | None
) -> None:
    if in_postgres(spec):
        await pg_state.write_purge(org, namespace, actor=actor)
        return
    await (ch or _default_client()).execute(
        sql(spec).write_purge,
        params={"org": org, "ns": namespace, "detail": "{}", "actor": actor},
        settings=STATE_WRITE_SETTINGS,
    )


async def request_purge_within(
    spec: IndexSpec,
    org: str,
    namespace: str,
    *,
    actor: str,
    due_by: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Join the namespace's purge window: the next audit after the window closes builds
    the index again, once for every automatic purge of the window. Nothing where
    `request_purge` writes nothing; nothing when a `purge` request newer than the build's
    start is pending, or a `purge_due` one newer than it closes no later than `due_by` (any,
    with None). Else one `purge_due` row whose window closes `PURGE_WINDOW_SECONDS` from
    now, or at `due_by` or the pending row's close when that is sooner: a window is only
    ever pulled in. `due_by` may be naive UTC, as a ClickHouse time reads. A state that
    cannot be read writes a `purge` row, which the next audit answers: a window it could
    not read may have closed with its rebuild still owed. Of a spec with scopes, whose
    purge rows are the namespace's, nothing only when every scope that reads a `method`
    row has such a request pending. A derived shadow's window is its build unit's under
    its target (`_purge_unit`), which its build answers once it closes. A failed write
    raises."""
    unit = await _purge_unit(spec, org, namespace)
    if unit is None:
        return
    spec, namespace = unit
    try:
        with own_write_reads():
            units = await namespace_units(spec, org, namespace, ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread state asks for the rebuild now
        log.warning("purge window of %s/%s not read: %s", log_value(org), log_value(namespace), e)
        await _write_purge(spec, org, namespace, actor=actor, ch=ch)
        return
    # A time read from ClickHouse is naive UTC.
    due_ms = 0 if due_by is None else int((as_aware_utc(due_by) - utc_now()).total_seconds() * 1000)
    if all(
        held.purge_pending()
        if due_by is None
        else held.purged_since_start() or held.purge_due_by(due_ms)
        for held in units.values()
        if held.method or not spec.scopes
    ):
        return
    if in_postgres(spec):
        await pg_state.write_purge_due(
            org, namespace, window_s=PURGE_WINDOW_SECONDS, due_by=due_by, actor=actor
        )
        return
    await (ch or _default_client()).execute(
        sql(spec).write_purge_due,
        params={
            "org": org,
            "ns": namespace,
            "window": PURGE_WINDOW_SECONDS,
            "due_by": due_by,
            "actor": actor,
        },
        settings=STATE_WRITE_SETTINGS,
    )

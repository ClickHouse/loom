"""Each memory scope is a build unit of its own (`MEMORY_INDEX.scopes`): its method is its
own `method` row or else the namespace's, its build reads its own `build` row alone, its
reset is the newer of its own and the namespace's, and every statement of its build
reads, fills and drops that scope's partitions. The state statements run on
clickhouse-local against the table as schemas/schema.sql has it.

A defect these fail on: a scope that serves or copies by the namespace-wide `build` row
once no process that builds namespaces whole is live, or leaves that process's graph
without a write's rows while one is, a scope with no row of its own that does not
follow the namespace's, a reset of one scope that rebuilds the other, a fill wait or a
graph sum that misses a scope's build, a graph sum that reads the build's ages or the
whole builds while none is live, a budget that leaves out that process's graphs and
builds while one is live or counts them once none is, a build statement that reads or
drops the other scope's partitions, a store for a scope no unit builds, a spec built
per scope whose state is Postgres's, a pass that turns a unit off or sweeps while such
a process is live, a namespace-wide `build` row kept once none is, a set of `ivf` over
a scope's graph in place, a scope's slot named apart from the methods' name of it, and
a purge request left unwritten for a namespace whose only `method` row is a scope's.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.core import instances
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec
from server.erasure.store import steps_index_vectors
from server.memory.app import vector_index_build as memory_build
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

S = index_state.sql(MEMORY_INDEX)
PRIVATE, SHARED = "private", "shared"
DETAIL = json.dumps({"model": "m", "width": 4, vi.GRAPH_BYTES: 30})


def _slot(kind: str, scope: str = "") -> str:
    return vi.unit_slot(MEMORY_INDEX, kind, scope)


def _row(ns: str, slot: str, value: str, detail: str = "{}") -> dict[str, Any]:
    return {"namespace": ns, "slot": slot, "value": value, "detail": detail}


def test_a_scope_reads_its_own_method_else_the_namespaces_and_its_own_build_alone() -> None:
    """A scope's own row wins; an empty one or none falls back to the namespace's. Index
    rows go to a scope whose method is `hnsw` and whose own `build` row names a model and
    a width; the namespace-wide `build` row names none for either scope."""
    rows = [
        _row("n", vi.METHOD, "exact"),
        _row("n", _slot(vi.METHOD, PRIVATE), vi.HNSW),
        _row("n", _slot(vi.BUILD, PRIVATE), vi.READY, DETAIL),
        _row("n", vi.BUILD, vi.READY, DETAIL),
        _row("m", vi.METHOD, vi.HNSW),
        _row("m", vi.BUILD, vi.READY, DETAIL),
        _row("e", _slot(vi.METHOD, SHARED), ""),
        _row("e", vi.METHOD, vi.HNSW),
    ]
    assert vi.unit_methods(rows, MEMORY_INDEX) == {
        ("n", PRIVATE): vi.HNSW,
        ("n", SHARED): "exact",
        ("m", PRIVATE): vi.HNSW,
        ("m", SHARED): vi.HNSW,
        ("e", PRIVATE): vi.HNSW,
        ("e", SHARED): vi.HNSW,
    }
    assert vi.build_targets(rows, MEMORY_INDEX) == {("n", PRIVATE): ("m", 4)}
    # While a process that builds namespaces whole is live, an `hnsw` scope with no
    # build row of its own takes the namespace-wide one's where the namespace-wide method
    # says `hnsw`: that process's graph of the scope.
    assert vi.build_targets(rows, MEMORY_INDEX, whole=True) == {
        ("n", PRIVATE): ("m", 4),
        ("m", PRIVATE): ("m", 4),
        ("m", SHARED): ("m", 4),
    }
    assert vi.indexed_namespaces(rows, MEMORY_INDEX) == {"n", "m", "e"}
    # A spec with no scopes is one unit a namespace, under the bare slots.
    whole = replace(MEMORY_INDEX, scopes=(), scope_class="")
    assert vi.unit_methods(rows, whole) == {
        ("n", ""): "exact",
        ("m", ""): vi.HNSW,
        ("e", ""): vi.HNSW,
    }
    assert vi.build_targets(rows, whole) == {("m", ""): ("m", 4)}


_STATE_ROW = (
    "INSERT INTO loom.memory_vector_state (org, namespace, slot, value, detail, written_at) "
    "SELECT 'o', {ns:String}, {slot:String}, {value:String}, {detail:String}, "
    "now64(3) + toIntervalSecond({at:Int32})"
)
_FILL_STARTED = "SELECT toString(now64(3) - toIntervalSecond({ago:Int32})) AS t"


class _Local:
    """The memory state table kept under `path`, each statement a clickhouse-local run."""

    def __init__(self, path: Path) -> None:
        self.path = path
        run([ddl("memory_vector_state")], "SELECT 1", path=path)

    def run(self, sql: str, **params: Any) -> list[dict[str, Any]]:
        return run([], sql, params, path=self.path)

    def put(self, ns: str, slot: str, value: str, detail: str = "{}", at: int = 0) -> None:
        self.run(_STATE_ROW, ns=ns, slot=slot, value=value, detail=detail, at=at)


@needs_clickhouse
def test_the_build_state_is_one_row_per_scope_of_its_own_rows(tmp_path: Path) -> None:
    """Each namespace that holds a row reads as two units. A unit's method is its own
    row's, else the namespace's; its build is its own row alone; its reset is the newer
    of its own and the namespace's, with the reason of that newer one."""
    ch = _Local(tmp_path)
    ch.put("n", vi.METHOD, "exact")
    ch.put("n", _slot(vi.METHOD, PRIVATE), vi.HNSW)
    ch.put("n", _slot(vi.BUILD, PRIVATE), vi.READY, DETAIL)
    ch.put("n", vi.BUILD, vi.BUILDING, DETAIL)  # a build of the release before
    ch.put("n", vi.RESET, "", json.dumps({"reason": vi.RESET_ERASURE}), at=-10)
    ch.put("n", _slot(vi.RESET, SHARED), "", json.dumps({"reason": vi.RESET_SET}))
    ch.put("e", vi.METHOD, vi.HNSW)
    ch.put("e", _slot(vi.METHOD, SHARED), "")

    states = {(s.namespace, s.scope): s for s in map(vi.index_state, ch.run(S.build_states))}
    assert set(states) == {("n", PRIVATE), ("n", SHARED), ("e", PRIVATE), ("e", SHARED)}
    private, shared = states["n", PRIVATE], states["n", SHARED]
    assert (private.method, private.build, private.detail.get("model")) == (vi.HNSW, vi.READY, "m")
    assert (shared.method, shared.build) == ("exact", "")
    assert shared.reset > private.reset > 0
    assert (private.reset_reason, shared.reset_reason) == (vi.RESET_ERASURE, vi.RESET_SET)
    assert (states["e", PRIVATE].method, states["e", SHARED].method) == (vi.HNSW, vi.HNSW)

    # One unit's read is the same row.
    rows = ch.run(S.build_state, org="o", ns="n")
    assert {r["scope"]: r["method"] for r in rows} == {PRIVATE: vi.HNSW, SHARED: "exact"}


@needs_clickhouse
def test_a_scopes_graph_and_fill_are_read_as_its_own(tmp_path: Path) -> None:
    """The memory budget counts a scope's ready graph under its scope while its method is
    `hnsw`, and a partition drop waits for a fill of either scope's build."""
    ch = _Local(tmp_path)
    ch.put("n", _slot(vi.METHOD, PRIVATE), vi.HNSW)
    ch.put("n", _slot(vi.BUILD, PRIVATE), vi.READY, DETAIL)
    ch.put("n", _slot(vi.METHOD, SHARED), "exact")
    ch.put("n", _slot(vi.BUILD, SHARED), vi.READY, json.dumps({vi.GRAPH_BYTES: 50}))

    def held(scope: str) -> tuple[int, int, int]:
        (row,) = ch.run(S.graph_bytes_held, org="o", ns="n", scope=scope)
        return int(row["deployment"]), int(row["org_bytes"]), int(row["namespace_bytes"])

    assert held(PRIVATE) == (30, 30, 30)
    assert held(SHARED) == (30, 30, 0)  # a scan's leftover graph loads nothing

    def wait() -> float:
        (row,) = ch.run(S.fill_wait, org="o", ns=["n"])
        return int(row["wait_ms"] or 0) / 1000

    assert wait() == 0.0
    started = ch.run(_FILL_STARTED, ago=10)[0]["t"]
    ch.put("n", _slot(vi.BUILD, SHARED), vi.BUILDING, json.dumps({vi.FILL_STARTED_AT: started}))
    assert 0 < wait() <= vi.FILL_TIME_LIMIT_SECONDS - 10


class _Recording:
    """A client that records each statement's text and parameters and answers a row
    that every build read of the memory store can take."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.row: dict[str, Any] = {
            "n": 1,
            "upto": ["private", "a", "u", "s", "k"],
            "partition_id": "ab12",
            "scope": PRIVATE,
            "scope_name": PRIVATE,
            "agent": "a",
            "user_id": "u",
            "session_id": "s",
            "memory_key": "k",
            "version": 1,
            "leg_name": "value",
            "distance": 0.1,
            "replica": "r",
            "keys": 1,
            "dead": 0,
            "expired": 0,
            "parts": 1,
            "estimate": 0,
            "disk_bytes": 0,
            "part_rows": [1],
        }

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return [self.row]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.calls.append((sql, dict(params or {})))
        return self.row

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append((sql, dict(params or {})))


async def test_every_statement_of_a_scopes_build_reads_that_scope_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope store binds its scope to every statement of the build, each of which
    reads the rows of that scope only."""
    ch = _Recording()
    warmed: list[dict[str, Any]] = []

    async def warm_up(_ch: Any, sql: str, params: dict[str, Any], **_: Any) -> dict[str, float]:
        warmed.append(params)
        return {}

    monkeypatch.setattr(repo.warm_replicas, "warm_up", warm_up)
    store = repo.ScopeStore(SHARED)
    key = (SHARED, "a", "u", "s", "k", 1, "value")
    of: dict[str, Any] = {"model": "m", "ch": ch}
    await store.batch_end("o", "n", after="", rows=10, **of)
    await store.missing("o", "n", dim=4, after="", upto="", **of)
    await store.fill("o", "n", dim=4, after="", upto="", rows=10, staged=True, **of)
    await store.counts("o", "n", after="", upto=None, **of)
    await store.partition_ids("o", "n", staged=True, **of)
    await store.parts("o", "n", **of)
    await store.stored_key("o", "n", **of)
    await store.staging_sample("o", "n", vectors=10, **of)
    await store.staging_held_keys("o", "n", keys=[key], **of)
    await store.warm("o", "n", of=key, count=10, candidate_list=10, seconds=1, **of)
    await store.staging_load_probe("o", "n", of=key, count=10, candidate_list=10, seconds=1, **of)
    await store.staging_nearest_keys(
        "o", "n", of=key, count=10, candidate_list=10, seconds=1, keys=5, **of
    )
    await store.staging_exact_neighbours("o", "n", dim=4, of=key, count=5, **of)

    built = [(sql, params) for sql, params in ch.calls if "system.parts" not in sql]
    assert len(built) == 12
    for sql, params in built:
        assert "scope = {scope:String}" in sql and params["scope"] == SHARED, sql
    assert [p["scope"] for p in warmed] == [SHARED]


def test_only_a_scope_has_a_memory_store_and_no_scope_has_postgres_state() -> None:
    """The memory plane's store is a scope's: the namespace-wide scope and `chunks`, which
    no unit builds, have none. A spec that builds its scopes apart keeps its state in
    ClickHouse: Postgres's build state holds a namespace's bare rows alone."""
    store = memory_build.MEMORY.store_of(PRIVATE)
    assert isinstance(store, repo.ScopeStore) and store.scope == PRIVATE
    for scope in ("", "chunks"):
        with pytest.raises(ValueError, match="no build unit"):
            memory_build.MEMORY.store_of(scope)
    with pytest.raises(ValueError, match="no Postgres state"):
        replace(MEMORY_INDEX, state_in_postgres=True)


async def test_a_scopes_build_drops_its_own_partitions_alone() -> None:
    """The drop a scope's build begins with or turns off by is the erasure step's drop of
    that scope's partitions, the staging table first; the namespace's whole drop is
    never sent for one scope."""
    sent: list[tuple[Any, ...]] = []

    async def drop_partitions(org: str, ns: str, table: str, keep: Any, scope: str) -> int:
        sent.append((org, ns, table, tuple(keep), scope))
        return 0

    async def whole(org: str, ns: str) -> int:
        raise AssertionError("a scope's build dropped the namespace's partitions")

    hooks = replace(
        memory_build.HOOKS, check_stop=lambda: None, drop_partitions=drop_partitions, drop=whole
    )
    await engine._drop(replace(memory_build.MEMORY, hooks=hooks), "o", "n", PRIVATE)
    assert sent == [
        ("o", "n", MEMORY_INDEX.staging_table, (), PRIVATE),
        ("o", "n", MEMORY_INDEX.index_table, (), PRIVATE),
    ]


async def test_the_erasure_steps_drop_of_one_scope_reads_its_partitions_alone() -> None:
    ch = _Recording()
    ch.row = {"partition_id": "ab12", "n": 3}
    table = MEMORY_INDEX.index_table
    n = await steps_index_vectors.drop_partitions_by_namespace(
        "o", "n", table=table, scope=PRIVATE, ch=ch
    )
    assert n == 3
    (read, params), (drop, dropped) = ch.calls
    assert "scope = {scope:String}" in read and params == {"org": "o", "ns": "n", "scope": PRIVATE}
    assert dropped == {"partition_id": "ab12"}
    with pytest.raises(ValueError, match="one namespace"):
        await steps_index_vectors.drop_partitions_by_namespace(
            "o", ["a", "b"], table=table, scope=PRIVATE, ch=ch
        )


@pytest.mark.parametrize("live", [True, False], ids=["older-live", "fleet-at-gate"])
async def test_no_unit_is_turned_off_or_swept_while_a_whole_namespace_build_is_live(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """A process below the memory index's migration builds each namespace whole, under
    rows this build does not read: while one is live no unit is turned off and nothing is
    swept, and once none is both run."""
    off = vi.IndexState("o", "n", "exact", 0, 0, False, "", 0, {}, {}, scope=SHARED)
    ran: list[str] = []

    async def build_states(spec: Any, **_: Any) -> list[vi.IndexState]:
        return [off]

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        assert migration == MEMORY_INDEX.scopes_migration
        return 0, live

    async def turn_off(plane: Any, state: vi.IndexState) -> str:
        ran.append(f"off:{state.scope}")
        return vi.OFF

    async def sweep(plane: Any, states: Any, **_: Any) -> int:
        ran.append("sweep")
        return 0

    async def work_refused() -> list[str]:
        return []

    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(engine.instances, "read_below", read_below)
    monkeypatch.setattr(engine, "get_client", lambda: None)
    monkeypatch.setattr(engine, "turn_off", turn_off)
    monkeypatch.setattr(engine, "sweep", sweep)
    monkeypatch.setattr(engine.org_registry, "work_refused", work_refused)
    hooks = replace(memory_build.HOOKS, resume_cursor=lambda: "0", set_cursor=lambda _c: None)
    outcome = await engine.run_once(replace(memory_build.MEMORY, hooks=hooks))

    if live:
        assert ran == [] and outcome == {engine.WAITING_FLEET: 1}
    else:
        assert ran == [f"off:{SHARED}", "sweep"]


@pytest.mark.parametrize("live", [True, False], ids=["older-live", "fleet-at-gate"])
async def test_the_namespace_wide_build_row_is_deleted_once_no_whole_namespace_build_is_live(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """The namespace-wide `build` row a process below the memory index's migration wrote
    is read and rewritten by no unit, and its cursor is a copy of a source key: the sweep
    deletes it once no such process is live, and keeps it while one is, whose build it
    is. It finds them by a read of that slot alone, and while one is live it holds the
    sweep with no outcome: no unit was held."""
    detail = {"cursor": json.dumps(["private", "a", "u", "s", "k"])}
    whole = [{"org": "o", "namespace": "n", "slot": vi.BUILD, "value": vi.READY, "detail": detail}]
    deleted: list[tuple[str, str, str]] = []
    read: list[tuple[str, ...]] = []

    async def build_states(spec: Any, **_: Any) -> list[vi.IndexState]:
        return []

    async def read_slots(spec: Any, slots: Any, **_: Any) -> list[dict[str, Any]]:
        assert spec is MEMORY_INDEX
        read.append(tuple(slots))
        return whole

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, live

    async def delete_build_row(org: str, ns: str, slot: str) -> None:
        deleted.append((org, ns, slot))

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(index_state, "read_slots", read_slots)
    monkeypatch.setattr(engine.instances, "read_below", read_below)
    monkeypatch.setattr(engine, "get_client", lambda: None)
    monkeypatch.setattr(engine.staging, "staged", nothing)
    monkeypatch.setattr(engine.org_registry, "work_refused", nothing)
    hooks = replace(
        memory_build.HOOKS,
        check_stop=lambda: None,
        delete_build_row=delete_build_row,
        resume_cursor=lambda: "0",
        set_cursor=lambda _c: None,
    )
    plane = replace(memory_build.MEMORY, hooks=hooks, orphans=nothing)
    outcome = await engine.run_once(plane)

    if live:
        assert (deleted, read, outcome) == ([], [], {})
    else:
        assert deleted == [("o", "n", vi.BUILD)] and outcome == {"swept": 1}
        assert read == [(vi.BUILD,)]


def test_a_scopes_build_keeps_the_graph_it_replaces_serving() -> None:
    """A scope's build row that keeps the graph it replaces serving is read so for that
    scope's searches; a scoped row of a class built by no unit is never parsed."""
    detail = json.dumps({vi.SERVING: vi.HNSW, vi.GRAPH: {"rows": 10}})
    rows = [
        _row("n", _slot(vi.METHOD, PRIVATE), vi.HNSW),
        _row("n", _slot(vi.BUILD, PRIVATE), vi.BUILDING, detail),
        _row("n", "build/code/repo", vi.BUILDING, detail),
    ]
    read = index_state._State(MEMORY_INDEX, rows, frozenset({"n"}), 0)
    assert read.values.serving_graphs == {("n", _slot(vi.BUILD, PRIVATE))}
    private = methods.method_from(read.values, "n", "memory", PRIVATE)
    assert (private.serving, private.phase, private.reason) == (vi.HNSW, "building", None)


async def test_a_purge_request_is_written_for_a_namespace_with_a_scopes_method_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redaction's purge request reaches a namespace whose only `method` row is a
    scope's, as a set writes it: its graph holds copies of the rows the writer deleted."""
    rows = [
        _row("a", _slot(vi.METHOD, PRIVATE), vi.HNSW),
        _row("b", vi.METHOD, vi.HNSW),
        _row("c", _slot(vi.BUILD, SHARED), vi.OFF),
    ]
    state = index_state._State(MEMORY_INDEX, rows, vi.indexed_namespaces(rows, MEMORY_INDEX), 0)

    async def cached(spec: Any, org: str, *, fresh: bool = False) -> index_state._State:
        return state

    monkeypatch.setattr(index_state, "_state", cached)
    purges = {ns: await index_state._has_method(MEMORY_INDEX, "o", ns) for ns in "abc"}
    assert purges == {"a": True, "b": True, "c": False}


def test_a_scopes_slot_is_the_one_the_methods_name() -> None:
    """A build unit's rows and the methods' rows of the same scope are one name, and the
    build state's statement builds them from the same prefix."""
    for kind in (vi.METHOD, vi.BUILD, vi.RESET):
        for scope in MEMORY_INDEX.scopes:
            assert _slot(kind, scope) == methods.slot(kind, "memory", scope)
            assert f"concat('{vi.scope_prefix(kind, 'memory')}', scope)" in S.build_states
        assert _slot(kind) == methods.slot(kind, "memory")


def test_ivf_waits_for_a_scopes_own_graph_to_drop() -> None:
    """A memory scope's partitions hold its graph while its own method, or with none the
    namespace's, is not `ivf` and its own `build` row is not `off`: the namespace-wide
    `build` row says nothing of them."""
    values = {
        ("n", _slot(vi.METHOD, PRIVATE)): "exact",
        ("n", _slot(vi.BUILD, PRIVATE)): vi.READY,
        ("n", vi.METHOD): vi.HNSW,
        ("n", vi.BUILD): vi.OFF,
        ("n", _slot(vi.BUILD, SHARED)): vi.OFF,
    }

    def in_place(scope: str) -> bool:
        return methods._graph_in_place(values, "n", "memory", scope, MEMORY_INDEX)

    assert (in_place(PRIVATE), in_place(SHARED)) == (True, False)
    values["n", _slot(vi.BUILD, PRIVATE)] = vi.OFF
    values["n", _slot(vi.BUILD, SHARED)] = vi.READY
    assert (in_place(PRIVATE), in_place(SHARED)) == (False, True)
    # The namespace-wide scope of documents reads the bare rows, as before.
    assert methods._graph_in_place({("n", vi.METHOD): vi.HNSW}, "n", "documents", "", MEMORY_INDEX)


@pytest.mark.parametrize(
    ("fleet", "live"), [(True, False), (False, True), (None, False)], ids=["at", "below", "unread"]
)
async def test_a_whole_namespace_build_is_live_by_the_fleet_of_the_scopes_migration(
    monkeypatch: pytest.MonkeyPatch, fleet: bool | None, live: bool
) -> None:
    """A fleet read below the migration from which scopes build apart holds a process
    that builds namespaces whole; one at it, or one that cannot be read, holds none, so a
    stale namespace-wide `build` row never counts for a fleet that left that build. A
    spec whose scopes always built apart reads no fleet."""
    instances._fleet.clear()
    asked: list[int] = []

    async def fleet_state(_ch: Any, migration: int) -> bool | None:
        asked.append(migration)
        return fleet

    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    monkeypatch.setattr(instances, "get_client", lambda: None)
    assert await index_state.whole_builds_live(MEMORY_INDEX) is live
    assert asked == [MEMORY_INDEX.scopes_migration]
    assert await index_state.whole_builds_live(replace(MEMORY_INDEX, scopes_migration=0)) is False
    assert asked == [MEMORY_INDEX.scopes_migration]
    instances._fleet.clear()


@pytest.mark.parametrize("live", [True, False], ids=["whole-live", "fleet-at-scopes"])
async def test_the_budget_counts_a_whole_namespace_build_while_it_may_be_live(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """The budget's states of the memory index are its units', and while a process that
    builds namespaces whole is live, each namespace's whole build as a unit of scope
    '' beside them: the graph that process loads and its build in flight."""
    unit = {"org": "o", "namespace": "n", "scope": PRIVATE, "method": vi.HNSW}
    whole = {"org": "o", "namespace": "n", "method": vi.HNSW, "build": vi.READY}
    asked: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            asked.append(sql)
            return [whole] if sql == S.whole_build_states else [unit]

    async def whole_builds_live(spec: IndexSpec) -> bool:
        return live

    monkeypatch.setattr(index_state, "whole_builds_live", whole_builds_live)
    states = await index_state.budget_states(MEMORY_INDEX, ch=_CH())  # type: ignore[arg-type]
    units = [(s.namespace, s.scope, s.build) for s in states]
    if live:
        assert units == [("n", PRIVATE, ""), ("n", "", vi.READY)]
        assert asked == [S.build_states, S.whole_build_states]
    else:
        assert units == [("n", PRIVATE, "")]
        assert asked == [S.build_states]


def test_the_graph_sums_read_the_method_and_build_rows_alone() -> None:
    """A weigh reads each unit's `method` and `build` rows and none of the ages the build
    decides on, and the whole builds' branch is in the statement read while one may be
    live alone."""
    assert "UNION ALL" not in S.graph_bytes_held and "UNION ALL" in S.graph_bytes_held_whole
    for statement in (S.graph_bytes_held, S.graph_bytes_held_whole):
        assert "_age_ms" not in statement and "{whole" not in statement


@needs_clickhouse
def test_the_graph_sums_count_a_whole_namespace_graph_only_while_asked(tmp_path: Path) -> None:
    """The namespace-wide `build` row's graph, of a namespace whose namespace-wide method
    is `hnsw`, counts as a unit of scope '' in the deployment's and the org's sums with
    `whole` alone, never in a scope's own; the statement of the whole builds reads it as
    one unit of scope ''."""
    ch = _Local(tmp_path)
    ch.put("n", vi.METHOD, vi.HNSW)
    ch.put("n", vi.BUILD, vi.READY, json.dumps({vi.GRAPH_BYTES: 70}))
    ch.put("n", _slot(vi.METHOD, PRIVATE), vi.HNSW)
    ch.put("n", _slot(vi.BUILD, PRIVATE), vi.READY, DETAIL)

    def held(whole: bool) -> tuple[int, int, int]:
        statement = S.graph_bytes_held_whole if whole else S.graph_bytes_held
        (row,) = ch.run(statement, org="o", ns="n", scope=PRIVATE)
        return int(row["deployment"]), int(row["org_bytes"]), int(row["namespace_bytes"])

    assert held(False) == (30, 30, 30)
    assert held(True) == (100, 100, 30)
    whole = [vi.index_state(r) for r in ch.run(S.whole_build_states)]
    assert [(s.namespace, s.scope, s.method, s.build) for s in whole] == [
        ("n", "", vi.HNSW, vi.READY)
    ]

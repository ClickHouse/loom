"""The vector method threshold watch: what one pass reads, judges and writes, where it
addresses a mirror's and a shadow's scopes, and the report and incidents read from its
slots."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import naming, org_registry, pg
from server.core.errors import AuthInsufficientError
from server.core.vectors import codes_state
from server.core.vectors.index import budget, methods, pg_state, placement, thresholds
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.core.vectors.index.domain import (
    REPORT_KINDS,
    HeldBytes,
    IndexState,
    Move,
    ReportSlot,
    graph_slot,
)
from server.core.vectors.index.state import SlotValues, SlotVectors
from server.knowledge.api.models_vector_search import VectorSearchReportInput
from server.knowledge.app import vector_search_report as report_app
from server.knowledge.domain.vector_copy import SHADOW_CLUSTERS_MIGRATION
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.domain.vector_method_report import EXPIRED_S, REWRITE_S
from server.knowledge.domain.vector_search_option import NO_RECOMMENDATION, no_recommendation
from server.knowledge.store import vector_method_watch as store
from server.knowledge.workers import vector_method_watch as watch
from server.memory.domain.vector_copy import MEMORY_SHADOW_MIGRATION
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX, state_spec
from server.observability import degradations
from server.settings import Settings, settings

MIRROR = "acl-0123456789abcdef01234567"


class World:
    """The stores one pass reads, and what it writes."""

    def __init__(self) -> None:
        self.sizes: list[store.Sized] = []
        self.graphs: dict[Any, store.Graph] = {}
        self.legs: list[tuple[str, str, int]] = []
        self.conflicts: dict[tuple[str, str], float] = {}
        self.slots: list[store.SlotRow] = []
        self.owners: dict[tuple[str, str], str] = {}
        # The slot values of memory's state table (True) and of the documents' (False),
        # and those of each other class's index, by its state table.
        self.values: dict[bool, SlotValues] = {True: SlotValues(), False: SlotValues()}
        self.class_values: dict[str, SlotValues] = {}
        self.written: list[ReportSlot] = []
        self.held = True
        self.leases: list[str] = []
        # The oldest replica's version; None when it cannot be read.
        self.clickhouse: str | None = "26.9.1.1"
        self.fleet = True
        # The migrations the fleet was asked to run.
        self.fleet_asked: list[int] = []
        # The days after which each (org, namespace)'s index rows expire (0: never).
        self.ttl_days: dict[tuple[str, str], int] = {}
        # Each (org, namespace)'s live chunks of the serving model, the namespaces read,
        # the query settings and the expiry days each count was sent with.
        self.live: dict[tuple[str, str], int] = {}
        self.live_read: list[tuple[str, str]] = []
        self.live_settings: list[Any] = []
        self.live_days: list[int] = []
        # The rows each namespace's memory graph build copies, the namespaces read, and
        # whether each read priced the chunk graph too.
        self.memory_rows: dict[tuple[str, str], int] = {}
        self.memory_read: list[tuple[str, str]] = []
        self.memory_chunks: list[bool] = []
        # The (class, org, namespace)s whose class graph rows were read.
        self.class_read: list[tuple[str, str, str]] = []
        # The graph bytes already held, of the deployment, the org and the namespace, and
        # the (org, namespace)s whose graph the budget weighed.
        self.graph_bytes = HeldBytes(0, 0, 0)
        self.budget_read: list[tuple[str, str]] = []
        # The `generation` rows, each of the documents' state table unless its `table`
        # names another, and the slots of each read of them.
        self.generations: list[dict[str, Any]] = []
        self.generations_read: list[list[str]] = []
        # The indexes whose build states the pass read, and the build states of each.
        self.build_states_read: list[Any] = []
        self.build_states: dict[Any, list[IndexState]] = {}
        # The setting a new placement of an org's document index is held behind ('' for
        # one with room; None when the part counts cannot be read), and the orgs placed.
        self.part_limit: str | None = ""
        self.placed: list[str] = []
        # Each (org, shadow)'s copy rows by label set, of documents or the rows memory's
        # build copies, the shadows whose copy was read, and the memory shadows whose
        # memories were.
        self.set_rows: dict[tuple[str, str], dict[int, int]] = {}
        self.set_rows_read: list[tuple[str, str]] = []
        self.source_rows_read: list[tuple[str, str]] = []

    def slot_rows(self) -> list[store.SlotRow]:
        """What the slots hold after the writes so far."""
        rows = {(r.org, r.namespace, r.slot): r for r in self.slots}
        for w in self.written:
            rows[w.org, w.namespace, w.slot] = store.SlotRow(
                w.org, w.namespace, w.slot, w.value, json.loads(w.detail), datetime.now(UTC)
            )
        return list(rows.values())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    @asynccontextmanager
    async def holding(name: str, **_: Any) -> AsyncIterator[bool]:
        w.leases.append(name)
        yield w.held

    async def slot_values(spec: Any, org: str) -> SlotValues:
        # The chunk index reads the memory index's state table.
        if spec in (DOCUMENT_INDEX, MEMORY_INDEX, MEMORY_CHUNK_INDEX):
            return w.values[spec != DOCUMENT_INDEX]
        return w.class_values.get(spec.state_table, SlotValues())

    async def declared(*_: Any, **__: Any) -> tuple[int, str]:
        return 1024, "i8"

    async def refused() -> list[str]:
        return []

    async def owners(keys: Any, *, live_only: bool = False, **_: Any) -> dict[Any, str]:
        assert live_only
        return {k: v for k, v in w.owners.items() if k in set(keys)}

    async def write(writes: Any, **_: Any) -> None:
        w.written += writes

    async def slots(org: str | None = None, **_: Any) -> list[store.SlotRow]:
        return [r for r in w.slot_rows() if org is None or r.org == org]

    async def sizes(**_: Any) -> list[store.Sized]:
        return w.sizes

    async def graphs(**_: Any) -> dict[Any, store.Graph]:
        return w.graphs

    async def legs(**_: Any) -> list[tuple[str, str, int]]:
        return w.legs

    async def conflicts(**_: Any) -> dict[tuple[str, str], float]:
        return w.conflicts

    async def clickhouse(ch: Any) -> str:
        if w.clickhouse is None:
            raise ConnectionError("replica unreachable")
        return w.clickhouse

    async def fleet(ch: Any, migration: int) -> bool:
        w.fleet_asked.append(migration)
        return w.fleet

    async def ttl_days(table: str, keys: Any) -> dict[tuple[str, str], int]:
        assert table == DOCUMENT_INDEX.index_table
        return {k: w.ttl_days.get(k, 0) for k in keys}

    async def live_chunks(
        org: str, namespace: str, *, model: str, days: int = 0, settings: Any = None, **_: Any
    ) -> int:
        w.live_read.append((org, namespace))
        w.live_settings.append(settings)
        w.live_days.append(days)
        return w.live.get((org, namespace), 10_000_000)

    async def memory_graph_rows(org: str, namespace: str, scope: str, *, chunks: bool) -> int:
        w.memory_read.append((org, namespace))
        w.memory_chunks.append(chunks)
        return w.memory_rows.get((org, namespace), 2_000_000)

    async def class_graph_rows(cls: str, org: str, namespace: str) -> int:
        w.class_read.append((cls, org, namespace))
        return 1_500_000

    async def read_slots(spec: Any, slots: Any, **_: Any) -> list[dict[str, Any]]:
        w.generations_read.append(list(slots))
        return [
            g
            for g in w.generations
            if g["slot"] in slots and g.get("table", DOCUMENT_INDEX.state_table) == spec.state_table
        ]

    async def build_states(spec: Any, org: str, **_: Any) -> list[Any]:
        w.build_states_read.append(spec)
        return [i for i in w.build_states.get(spec, []) if i.org == org]

    async def choose(spec: Any, org: str, *, fleet_ready: bool, **_: Any) -> placement.Placement:
        assert spec == DOCUMENT_INDEX and fleet_ready == w.fleet
        w.placed.append(org)
        if w.part_limit is None:
            raise ConnectionError("parts unreadable")
        return placement.Placement(None if w.part_limit else spec.index_table, w.part_limit)

    async def set_rows(org: str, shadow: str, *, model: str, **_: Any) -> dict[int, int]:
        w.set_rows_read.append((org, shadow))
        return w.set_rows.get((org, shadow), {})

    async def source_set_rows(org: str, target: str, *, model: str) -> dict[int, int]:
        shadow = naming.shadow_of(target)
        w.source_rows_read.append((org, shadow))
        return w.set_rows.get((org, shadow), {})

    async def graph_bytes_held(spec: Any, org: str, namespace: str, **_: Any) -> HeldBytes:
        if spec == DOCUMENT_INDEX:
            w.budget_read.append((org, namespace))
            return w.graph_bytes
        return HeldBytes(0, 0, 0)

    monkeypatch.setattr(watch.leases, "holding", holding)
    monkeypatch.setattr(watch.index_state, "slot_values", slot_values)
    monkeypatch.setattr(watch.index_state, "declared_index", declared)
    monkeypatch.setattr(watch.index_state, "org_build_states", build_states)
    monkeypatch.setattr(watch.index_state, "read_slots", read_slots)
    monkeypatch.setattr(watch.placement, "choose", choose)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(watch.mirrors, "owners_of", owners)
    monkeypatch.setattr(report_app.mirrors, "owners_of", owners)
    monkeypatch.setattr(store, "scope_rows", sizes)
    monkeypatch.setattr(store, "graph_rows", graphs)
    monkeypatch.setattr(store, "ledger_legs", legs)
    monkeypatch.setattr(store, "conflict_p95", conflicts)
    monkeypatch.setattr(store, "report_slots", slots)
    monkeypatch.setattr(store, "write_slots", write)
    monkeypatch.setattr(watch.preflight, "oldest_replica_version", clickhouse)
    monkeypatch.setattr(watch, "fleet_at", fleet)
    monkeypatch.setattr(watch.retention_stamp, "index_ttl_days", ttl_days)
    monkeypatch.setattr(watch.chunk_index, "live_chunks", live_chunks)
    monkeypatch.setattr(watch.memory_vector_index_build, "graph_rows", memory_graph_rows)
    monkeypatch.setattr(watch.class_index_build, "graph_rows", class_graph_rows)
    monkeypatch.setattr(watch.copy_repo, "set_rows", set_rows)
    monkeypatch.setattr(watch.memory_shadow_clusters, "copy_set_rows", set_rows)
    monkeypatch.setattr(watch.memory_shadow_clusters, "source_set_rows", source_set_rows)
    monkeypatch.setattr(index_state, "graph_bytes_held", graph_bytes_held)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 64 * 1024**3)
    thresholds.record_levels(None)
    return w


def run(w: World) -> dict[str, int]:
    return asyncio.run(watch.run_once())


def written(w: World, kind: str = store.THRESHOLD) -> dict[tuple[str, str], Any]:
    """The rows of `kind` the passes wrote, each detail read."""
    return {
        (x.namespace, x.slot): x._replace(detail=json.loads(x.detail))
        for x in w.written
        if x.slot.startswith(f"{kind}/")
    }


def leg(ns: str, cls: str, scope: str, method: str, would: str = "-", skipped: str = "-") -> str:
    return f"{ns}|{cls}|{scope}|{method}|{skipped}|{would}|search"


def test_a_pass_writes_a_scope_past_the_report_share_and_again_only_on_a_change(
    world: World,
) -> None:
    world.sizes = [
        store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True),
        store.Sized("memory", "acme", "small", "shared", 10_000, graphed=True),
    ]
    assert run(world) == {"scopes": 2, "listed": 1, "written": 1}
    row = written(world)["support", "threshold/memory/shared"]
    assert row.value == "report" and row.vector_class == "memory"
    assert row.detail["share"] == 0.92 and row.detail["binding"] == "vector_rows"
    assert (
        written(world, store.NOT_HELPING)["support", "not_helping/memory/shared"].value == "clear"
    )
    # Unchanged and fresh: nothing written, nor just under an hour old.
    world.slots, world.written = world.slot_rows(), []
    assert run(world)["written"] == 0
    fresh = world.slots
    world.slots = [r._replace(written_at=r.written_at - _aged(-60)) for r in fresh]
    assert run(world)["written"] == 0
    # An hour old: written again.
    world.slots = [r._replace(written_at=r.written_at - _aged(60)) for r in fresh]
    assert run(world)["written"] == 1


def _aged(margin_s: float) -> timedelta:
    """`REWRITE_S`, the age at which a scope's slots are written again, and `margin_s`."""
    return timedelta(seconds=REWRITE_S + margin_s)


def test_an_expired_slot_holds_no_hysteresis(world: World) -> None:
    """A slot as old as `EXPIRED_S` reads as never evaluated: a scope at 0.6 of its
    threshold after it judges `clear`, where a fresh `over` slot would hold it `report`."""
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 642_000, graphed=True)]
    # Judged clear after an expired slot, the scope has nothing to report: none is written.
    for age, judged in ((EXPIRED_S - 60, ["report"]), (EXPIRED_S, [])):
        at = datetime.now(UTC) - timedelta(seconds=age)
        world.slots = [
            store.SlotRow("acme", "support", "threshold/memory/shared", "over", {}, at),
            store.SlotRow("acme", "support", "not_helping/memory/shared", "clear", {}, at),
        ]
        world.written = []
        run(world)
        assert [r.value for r in written(world).values()] == judged


def test_a_listed_scope_the_watch_no_longer_judges_expires(world: World) -> None:
    """A scope whose rows are gone, or whose org takes no work, is not judged and its
    slots are not rewritten: two rewrites on, the report and the status read it as never
    evaluated, as the gauges already do."""
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True)]
    run(world)
    world.slots, world.written = world.slot_rows(), []
    world.sizes = []
    assert run(world) == {"scopes": 0, "listed": 0, "written": 0}
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert entry.threshold_state == "over"
    world.slots = [
        r._replace(written_at=r.written_at - timedelta(seconds=EXPIRED_S)) for r in world.slots
    ]
    assert asyncio.run(report_app.rows("acme", None)) == []
    assert report_app.scope_threshold({r.slot.partition("/")[0]: r for r in world.slots}) is None


def test_a_scope_that_shrinks_below_the_clear_share_is_written_clear(world: World) -> None:
    """It is written clear once, and then not again: a scope with nothing to report keeps
    no slot fresh, and its status reads none, as for a scope never listed."""
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]
    run(world)
    world.slots, world.written = world.slot_rows(), []
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 400_000, graphed=True)]
    run(world)
    assert written(world)["support", "threshold/memory/shared"].value == "clear"
    world.slots, world.written = world.slot_rows(), []
    world.slots = [r._replace(written_at=r.written_at - _aged(60)) for r in world.slots]
    assert run(world)["written"] == 0
    assert report_app.scope_threshold({r.slot.partition("/")[0]: r for r in world.slots}) is None


def test_the_check_and_clear_shares_place_a_scopes_state(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At or past the check share a scope reads `over`, and a listed scope stays listed
    until it falls below the clear share."""
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]
    monkeypatch.setattr(settings, "vector_method_check_share", 0.9)
    run(world)
    slot = "support", "threshold/memory/shared"
    assert written(world)[slot].value == "over"  # 0.92 of the threshold
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 400_000, graphed=True)]
    monkeypatch.setattr(settings, "vector_method_clear_share", 0.3)
    run(world)
    assert written(world)[slot].value == "report"  # 0.37
    monkeypatch.setattr(settings, "vector_method_clear_share", 0.5)
    run(world)
    assert written(world)[slot].value == "clear"


@pytest.mark.parametrize(
    "shares",
    [
        {"vector_method_clear_share": 0.8, "vector_method_report_share": 0.8},
        {"vector_method_report_share": 0.9, "vector_method_check_share": 0.85},
    ],
    ids=["clear at report", "report past check"],
)
def test_shares_out_of_order_are_refused_at_load(shares: dict[str, float]) -> None:
    with pytest.raises(ValidationError, match="LOOM_VECTOR_METHOD_REPORT_SHARE"):
        Settings(**shares)


def test_an_unreadable_setting_writes_nothing_and_raises(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]

    def broken(cls: str) -> int:
        raise ValueError(f"unknown vector class {cls!r}")

    monkeypatch.setattr(thresholds, "scan_rows", broken)
    with pytest.raises(ValueError):
        run(world)
    assert world.written == []


def test_a_new_document_namespace_configured_hnsw_is_never_flagged(world: World) -> None:
    """Below the graph minimum on the scan, it opens no not-helping slot, raises no entry
    or incident and adds nothing to the gauge. Its mostly filtered searches keep its
    slots as rarely served, which a dry run of `hnsw` warns of."""
    world.values[False] = SlotValues({("fresh", "method"): "hnsw"})
    world.sizes = [store.Sized("documents", "acme", "fresh", "", 50_000, graphed=True)]
    world.legs = [("acme", leg("fresh", "documents", "", "codes_first", "filtered"), 500)]
    assert run(world)["listed"] == 0
    hurt = written(world, store.NOT_HELPING)["fresh", "not_helping/documents/"]
    assert hurt.value == "clear" and hurt.detail["rarely_served"] is True
    assert hurt.detail["filtered_share"] == 1.0
    world.slots = world.slot_rows()
    assert asyncio.run(report_app.rows("acme", None)) == []
    levels = thresholds.levels()
    assert levels is not None and levels.not_helping["documents"] == 0
    assert levels.rows["documents", "codes_first"] == 50_000
    # Once its reads are no longer mostly filtered, it is written once more and expires.
    world.written, world.legs = [], []
    assert run(world)["written"] == 1
    assert written(world)["fresh", "threshold/documents/"].detail["rarely_served"] is False
    world.slots, world.written = world.slot_rows(), []
    assert run(world)["written"] == 0


def test_a_documents_namespace_on_the_default_graph_is_told_to_set_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no `method` row a documents namespace is configured `hnsw` by the class
    default, and the scan serves while no build of its graph is asked for: past its
    threshold on the scan it is told `hnsw`, which a set asks for, with the graph's
    estimate."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    world.sizes = [store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert row.value == "report"
    assert (row.detail["configured"], row.detail["serving"]) == ("hnsw", "codes_first")
    assert row.detail["recommended"] == ["hnsw"] and row.detail["cost"]["memory_bytes"] > 0
    # Once the admin sets it, the next pass writes the build's phase in its place.
    world.slots, world.written = world.slot_rows(), []
    world.values[False] = SlotValues({("big", "method"): "hnsw"})
    assert run(world)["written"] == 1
    row = written(world)["big", "threshold/documents/"]
    assert row.detail["recommended"] == [] and row.detail["pending_build"] == "queued"


def test_a_namespace_waiting_on_the_graph_it_set_is_not_told_to_set_it_again(
    world: World,
) -> None:
    """A set of `hnsw` over a row that holds it changes nothing while its build waits,
    runs or is held: the entry names the build's phase instead. A failed build is set
    again to start it, so it is told `hnsw`, written at the next pass as advice that
    changed."""
    world.values[False] = SlotValues({("big", "method"): "hnsw", ("big", "build"): "building"})
    world.sizes = [store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert row.value == "report" and row.detail["recommended"] != ["hnsw"]
    assert row.detail["recommended"] == [] and row.detail["cost"] is None
    assert row.detail["pending_build"] == "building"
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert entry.pending_build == "building"
    world.written = []
    world.values[False] = SlotValues({("big", "method"): "hnsw", ("big", "build"): "failed"})
    assert run(world)["written"] == 1
    row = written(world)["big", "threshold/documents/"]
    assert row.detail["recommended"] == ["hnsw"] and row.detail["pending_build"] is None


@pytest.mark.parametrize(
    ("build", "phase"), [("", "queued"), ("building", "building"), ("held", "held")]
)
def test_a_documents_namespace_whose_default_graph_is_asked_for_names_its_build(
    world: World, monkeypatch: pytest.MonkeyPatch, build: str, phase: str
) -> None:
    """Once the index build asked for the default graph of a namespace past the graph
    minimum, a set of `hnsw` writes the `method` row alone and queues nothing: while that
    graph waits, builds or is held, the entry names the phase and recommends nothing."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    rows = {("big", "build"): build} if build else {}
    world.values[False] = SlotValues(rows, graphs=["big"])
    world.sizes = [store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "report",
        "hnsw",
        "codes_first",
    )
    assert (row.detail["recommended"], row.detail["pending_build"]) == ([], phase)
    assert row.detail["cost"] is None and world.live_read == []


@pytest.mark.parametrize("method", ["hnsw", ""])
@pytest.mark.parametrize(
    ("clusters", "phase"),
    [("queued", "queued"), ("clustering", "building"), ("verifying", "building")],
)
def test_a_graph_waiting_for_its_copys_clusters_names_their_build(
    world: World, monkeypatch: pytest.MonkeyPatch, method: str, clusters: str, phase: str
) -> None:
    """A built graph past the scan threshold serves once its coded copy's clusters do:
    the scan serves meanwhile, and a set of `hnsw`, by a `method` row or over the class
    default's graph, queues nothing. The entry names the clusters' phase; once they fail,
    a set of `hnsw` begins again, so it is told `hnsw`."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    copy = methods.slot("copy", "documents")

    def waiting(value: str) -> SlotValues:
        rows = {("big", "build"): "ready", ("big", "clusters"): value}
        if method:
            rows["big", "method"] = method
        vectors = {("big", copy): SlotVectors("acme-embed", 3_000_000)}
        return SlotValues(rows, vectors=vectors, graphs=["big"])

    world.values[False] = waiting(clusters)
    world.sizes = [store.Sized("documents", "acme", "big", "", 3_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "over",
        "hnsw",
        "codes_first",
    )
    assert (row.detail["recommended"], row.detail["pending_build"]) == ([], phase)
    world.slots, world.written = world.slot_rows(), []
    world.values[False] = waiting("failed")
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert row.detail["pending_build"] is None and "hnsw" in row.detail["recommended"]


@pytest.mark.parametrize(
    ("build", "phase"),
    [("queued", "queued"), ("clustering", "building"), ("verifying", "building")],
)
def test_a_memory_scope_on_the_default_clusters_names_the_copy_the_other_asked_for(
    world: World, monkeypatch: pytest.MonkeyPatch, build: str, phase: str
) -> None:
    """A memory scope that follows an `ivf` class default reads the namespace's one coded
    copy, whose build the other scope's row asked for: a set of `ivf` on it queues
    nothing while that build waits, trains, fills or checks, so the entry names the phase
    and recommends nothing, a graph included."""
    monkeypatch.setattr(settings, "vector_method_default_memory", "ivf")
    rows = {("support", "method/memory/private"): "ivf", ("support", "build"): build}
    world.values[True] = SlotValues(rows)
    world.sizes = [
        store.Sized("memory", "acme", "support", "private", 500_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "over",
        "ivf",
        "codes_first",
    )
    assert (row.detail["recommended"], row.detail["pending_build"]) == ([], phase)
    assert row.detail["cost"] is None


@pytest.mark.parametrize(
    ("refusal", "named"),
    [
        ("indexes_off", "indexes_off"),
        ("clickhouse_floor", "clickhouse_release"),
        ("clickhouse_unread", "clickhouse_release"),
        ("fleet", "fleet_upgrading"),
        ("memory_budget", "memory_budget"),
    ],
)
def test_a_graph_the_set_would_refuse_is_withheld_and_its_refusal_named(
    world: World, monkeypatch: pytest.MonkeyPatch, refusal: str, named: str
) -> None:
    """`knowledge.vector_search_set` refuses `hnsw` with every index off, below Loom's
    ClickHouse floor or with the version unread, while a process is below the migration
    the set waits for, and past the memory budget beside the graphs already held: a
    namespace's documents on the default graph, and its memory, past their threshold are
    told nothing the set would refuse, and their entries name why."""
    match refusal:
        case "indexes_off":
            monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
        case "clickhouse_floor":
            world.clickhouse = "25.3.1.1"
        case "clickhouse_unread":
            world.clickhouse = None
        case "fleet":
            world.fleet = False
        case "memory_budget":
            # The other namespaces' graphs already fill the budget.
            world.graph_bytes = HeldBytes(64 * 1024**3, 0, 0)
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    world.sizes = [
        store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True),
        store.Sized("memory", "acme", "big", "shared", 984_400, graphed=True),
    ]
    run(world)
    for slot in ("threshold/documents/", "threshold/memory/shared"):
        row = written(world)["big", slot]
        assert row.value == "report" and row.detail["recommended"] == []
        assert row.detail["graph_refused"] == named and row.detail["cost"] is None
    world.slots = world.slot_rows()
    entries = asyncio.run(report_app.rows("acme", None))
    assert {e.graph_refused for e in entries} == {named}
    if refusal == "fleet":
        assert set(world.fleet_asked) == {
            max(methods.METHOD_SLOTS_MIGRATION, state_spec(c).migration) for c in VECTOR_CLASSES
        }


@pytest.mark.parametrize(
    "limit", ["vector_index_part_budget", "vector_index_parts_per_org_max", None]
)
def test_a_graph_a_new_placement_holds_for_its_parts_is_withheld(
    world: World, monkeypatch: pytest.MonkeyPatch, limit: str | None
) -> None:
    """The set refuses `hnsw` on a namespace whose index it would place anew while every
    index table offered is at its part budget or the org's share of it, or their parts
    cannot be read: that namespace is told nothing and names `part_budget`, and its graph
    is not weighed. A namespace whose index is placed already keeps its table, and a
    memory graph places nothing: each is still told `hnsw`, from one placement of the
    org."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    world.part_limit = limit
    placed = IndexState(
        "acme", "kept", "", 0, 0, False, "", 0, {}, {}, placed=DOCUMENT_INDEX.tables[1]
    )
    world.build_states = {DOCUMENT_INDEX: [placed]}
    world.sizes = [
        store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True),
        store.Sized("documents", "acme", "kept", "", 2_000_000, graphed=True),
        store.Sized("memory", "acme", "big", "shared", 984_400, graphed=True),
    ]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == ([], "part_budget")
    assert row.detail["cost"] is None
    for ns, slot in (("kept", "threshold/documents/"), ("big", "threshold/memory/shared")):
        detail = written(world)[ns, slot].detail
        assert (detail["recommended"], detail["graph_refused"]) == (["hnsw"], None)
    assert world.placed == ["acme"] and world.live_read == [("acme", "kept")]
    world.slots = world.slot_rows()
    entries = asyncio.run(report_app.rows("acme", None))
    entry = next(e for e in entries if (e.namespace, e.vector_class) == ("big", "documents"))
    assert report_app.advice_text(entry).endswith(NO_RECOMMENDATION["part_budget"])
    # Once a table has room, the graph is told again.
    world.written, world.placed, world.part_limit = [], [], ""
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == (["hnsw"], None)


def test_a_namespace_below_the_graph_minimum_or_under_a_retention_is_told_a_graph(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The set takes a graph of a namespace with fewer live chunks than the graph minimum
    (its dry run warns) and of one whose chunks expire (the index rows expire with them):
    the graph is weighed by the live chunks not past their expiry, and told."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    world.ttl_days = {("acme", "big"): 30}
    # Its physical rows hold old versions and another model's: far fewer are live.
    world.live = {("acme", "big"): 150_000}
    world.sizes = [store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == (["hnsw"], None)
    assert world.live_days == [30] and world.budget_read == [("acme", "big")]


def test_the_graph_rows_and_the_budget_are_read_only_for_a_namespace_told_a_graph(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph is weighed as the set weighs it, and only where the pass would tell
    `hnsw`: a namespace's documents by their live chunks, counted by the set's own reader
    under the size reads' bounds, and a memory scope's graph, which a build unit of its
    own fills, by the rows that build copies. Once the budget has room, the next pass
    tells each graph again."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    world.sizes = [
        store.Sized("documents", "acme", "big", "", 2_000_000, graphed=True),
        store.Sized("documents", "acme", "small", "", 10_000, graphed=True),
        store.Sized("memory", "acme", "big", "shared", 984_400, graphed=True),
        store.Sized("memory", "acme", "small", "shared", 10_000, graphed=True),
    ]
    world.graph_bytes = HeldBytes(64 * 1024**3, 0, 0)
    run(world)
    assert world.live_read == [("acme", "big")] and world.memory_read == [("acme", "big")]
    assert world.live_settings == [store.SIZE_SETTINGS]
    assert world.budget_read == [("acme", "big"), ("acme", "big")]
    for slot in ("threshold/documents/", "threshold/memory/shared"):
        detail = written(world)["big", slot].detail
        assert (detail["recommended"], detail["graph_refused"]) == ([], "memory_budget")
    world.slots, world.written = world.slot_rows(), []
    world.graph_bytes = HeldBytes(0, 0, 0)
    assert run(world)["written"] == 2
    for slot in ("threshold/documents/", "threshold/memory/shared"):
        detail = written(world)["big", slot].detail
        assert (detail["recommended"], detail["graph_refused"]) == (["hnsw"], None)
        assert detail["cost"]["memory_bytes"] > 0


def test_a_memory_scope_is_told_its_own_graph_priced_with_the_chunk_graph_a_set_builds(
    world: World,
) -> None:
    """A set of `hnsw` on a memory scope builds that scope's own graph and, while neither
    memory scope asks for a graph yet, the namespace's chunk graph beside it: past its
    threshold the scope is told `hnsw` with the estimate of both, and the budget weighs
    the rows of both. Once the other scope asks for a graph, the chunk graph is built
    already and the scope's graph is priced alone. A refusal of every graph of the class
    is named in the recommendation's place."""
    world.sizes = [
        store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True),
        store.Sized("memory", "acme", "support", "chunks", 400_000, graphed=False),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert row.value == "report" and row.detail["recommended"] == ["hnsw"]
    assert row.detail["graph_refused"] is None and row.detail["cost"]["build_seconds"] > 0
    both = budget.graph_model_bytes([984_400 + 400_000], 1024, "i8")
    assert row.detail["cost"]["memory_bytes"] == both and world.memory_chunks == [True]
    world.slots, world.written, world.memory_chunks = [], [], []
    world.values[True] = SlotValues({("support", "method/memory/private"): "hnsw"})
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    own = budget.graph_model_bytes([984_400], 1024, "i8")
    assert row.detail["cost"]["memory_bytes"] == own and world.memory_chunks == [False]
    world.slots, world.written, world.fleet = [], [], False
    run(world)
    assert written(world)["support", "threshold/memory/shared"].detail["graph_refused"] == (
        "fleet_upgrading"
    )


def test_a_memory_scope_past_its_threshold_is_told_hnsw_and_ivf_on_its_namespaces_copy(
    world: World,
) -> None:
    """One `ivf` build of a memory namespace clusters both memory scopes' rows into one
    copy, and a read probes its own scope's rows of the clusters: a scope at 1.05 of its
    threshold is told `hnsw` and `ivf`, and with the graph refused `ivf` alone, costed on
    the clusters a build of both scopes' 1,623,500 rows trains. The budget weighs the
    router as the set does: once the graphs already held leave no room for it either,
    both are withheld. The private scope, below its share, is told nothing."""
    world.sizes = [
        store.Sized("memory", "acme", "support", "private", 500_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.value, row.detail["recommended"]) == ("over", ["hnsw", "ivf"])
    assert ("support", "threshold/memory/private") not in written(world)
    # The other namespaces' graphs leave 1 GiB of the budget: too little for the graph,
    # room for the router.
    world.slots, world.written = [], []
    world.graph_bytes = HeldBytes(63 * 1024**3, 0, 0)
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == (["ivf"], "memory_budget")
    # 162 clusters of 1,024 float32 dimensions.
    assert row.detail["cost"]["memory_bytes"] == 162 * 1024 * 4
    world.slots, world.written = [], []
    world.graph_bytes = HeldBytes(64 * 1024**3, 0, 0)
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == ([], "memory_budget")
    assert row.detail["cost"] is None


def test_a_memory_scope_serving_ivf_reads_its_namespaces_generation(world: World) -> None:
    """A memory scope's clusters are its namespace's, whose `generation` row its build
    writes for both scopes: 80 probes of 100 clusters read 0.84 of the scope's threshold,
    and the scope is not told the method it serves."""
    build, generation = methods.slot("build", "memory"), methods.slot("generation", "memory")
    gen = methods.generation_value(3, "a1b2c3d4")
    rows = {
        ("support", "method/memory/shared"): "ivf",
        ("support", build): "ready",
        ("support", generation): gen,
    }
    world.values[True] = SlotValues(rows, clustered=[("support", build)])
    world.generations = [
        {"org": "acme", "namespace": "support", "slot": generation, "value": gen}
        | {"detail": {"clusters": 100, "probes": 80}, "table": MEMORY_INDEX.state_table}
    ]
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True)]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.value, row.detail["serving"], row.detail["binding"]) == (
        "report",
        "ivf",
        "vector_rows",
    )
    assert row.detail["share"] == 0.84 and "ivf" not in row.detail["recommended"]
    assert world.generations_read == [[generation]]


def test_a_memory_scope_names_the_graph_its_own_set_asked_for_until_it_serves(
    world: World,
) -> None:
    """A memory scope whose own `method` row says `hnsw` names its build's phase while
    the graph is held; a failed build is told `hnsw`, since a set starts it again."""
    method, build = "method/memory/shared", "build/memory/shared"
    held = {("support", method): "hnsw", ("support", build): "held"}
    world.values[True] = SlotValues(held)
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert row.value == "report" and row.detail["recommended"] == []
    assert (row.detail["pending_build"], row.detail["graph_refused"]) == ("held", None)
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    why = no_recommendation(entry.scope, entry.pending_build, entry.graph_refused)
    assert why == NO_RECOMMENDATION["held"]
    world.written = []
    world.values[True] = SlotValues({("support", method): "hnsw", ("support", build): "failed"})
    assert run(world)["written"] == 1
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.detail["recommended"], row.detail["pending_build"]) == (["hnsw"], None)


@pytest.mark.parametrize(
    ("build", "phase"),
    [("", "queued"), ("queued", "queued"), ("clustering", "building"), ("verifying", "building")],
)
def test_a_memory_scope_names_the_clusters_its_own_set_asked_for_until_they_serve(
    world: World, build: str, phase: str
) -> None:
    """A memory scope's set of `ivf` is no checked move: its own `method` row names the
    clusters, and the scan serves while the namespace's build trains, fills or checks
    them. The scope names that phase and is told nothing, neither `ivf` again nor a
    graph; a failed build is told `ivf`, since a set starts it again."""
    method = "method/memory/shared"
    rows = {("support", method): "ivf"} | ({("support", "build"): build} if build else {})
    world.values[True] = SlotValues(rows)
    world.sizes = [
        store.Sized("memory", "acme", "support", "private", 500_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "over",
        "ivf",
        "codes_first",
    )
    assert (row.detail["recommended"], row.detail["pending_build"]) == ([], phase)
    assert row.detail["cost"] is None
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert report_app.advice_text(entry).endswith(NO_RECOMMENDATION[phase])
    world.written = []
    world.values[True] = SlotValues({("support", method): "ivf", ("support", "build"): "failed"})
    assert run(world)["written"] == 1
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.detail["recommended"], row.detail["pending_build"]) == (["hnsw", "ivf"], None)


def test_a_memory_scope_on_the_default_clusters_reads_them_while_the_other_asks_for_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory scope that follows an `ivf` class default reads the namespace's clusters
    while the other scope's row asks for their build: it is judged on them, at the
    generation that build wrote. While no scope's row asks for them, both scopes are
    judged on the scan, and the one past its threshold is told `ivf`."""
    monkeypatch.setattr(settings, "vector_method_default_memory", "ivf")
    build, generation = methods.slot("build", "memory"), methods.slot("generation", "memory")
    gen = methods.generation_value(3, "a1b2c3d4")
    rows = {
        ("support", "method/memory/private"): "ivf",
        ("support", build): "ready",
        ("support", generation): gen,
    }
    world.values[True] = SlotValues(rows, clustered=[("support", build)])
    world.generations = [
        {"org": "acme", "namespace": "support", "slot": generation, "value": gen}
        | {"detail": {"clusters": 100, "probes": 80}, "table": MEMORY_INDEX.state_table}
    ]
    world.sizes = [
        store.Sized("memory", "acme", "support", "private", 500_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    # 80 probes of 100 clusters of 1,123,500 rows: 0.84 of the threshold.
    assert (row.detail["configured"], row.detail["serving"], row.detail["share"]) == (
        "ivf",
        "ivf",
        0.84,
    )
    assert "ivf" not in row.detail["recommended"] and world.generations_read == [[generation]]
    world.slots, world.written, world.generations_read = [], [], []
    world.values[True] = SlotValues(
        {k: v for k, v in rows.items() if k[1] != "method/memory/private"},
        clustered=[("support", build)],
    )
    run(world)
    row = written(world)["support", "threshold/memory/shared"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "over",
        "ivf",
        "codes_first",
    )
    assert row.detail["recommended"] == ["hnsw", "ivf"] and world.generations_read == []
    assert ("support", "threshold/memory/private") not in written(world)


def test_the_live_chunk_count_runs_under_the_settings_it_is_sent() -> None:
    """The watch counts a namespace's live chunks with the set's own reader, which sends
    the count under the size reads' priority, threads and time."""

    class _Count:
        settings: Any = None

        async def query_all(self, sql: str, params: Any, *, settings: Any = None) -> Any:
            self.settings = settings
            return [{"n": 7}]

    ch: Any = _Count()
    count = watch.chunk_index.live_chunks(
        "acme", "big", model="m", settings=store.SIZE_SETTINGS, ch=ch
    )
    assert asyncio.run(count) == 7
    assert ch.settings == {"max_execution_time": 60, "max_threads": 2, "priority": 10}


def test_a_class_on_a_column_without_a_codec_is_not_told_codes_first(world: World) -> None:
    """`codes_first` reads as `exact` on a table whose vector column carries no codec: a
    scope past its exact threshold there is not told the method it already serves."""
    codes_state.set_coded(set())
    world.sizes = [store.Sized("code", "acme", "api-main", "", 150_000, graphed=False)]
    run(world)
    row = written(world)["api-main", "threshold/code/"]
    assert (row.detail["configured"], row.detail["serving"]) == ("exact", "exact")
    assert row.value == "report" and row.detail["recommended"] == []


def test_the_memory_chunks_scope_is_judged_on_what_it_serves_and_told_no_method(
    world: World,
) -> None:
    """The `chunks` scope follows the private and shared scopes and no set writes it. Past
    its threshold on the scan it is told no method, and its entry says to set those
    scopes."""
    world.sizes = [store.Sized("memory", "acme", "support", "chunks", 984_400, graphed=False)]
    run(world)
    row = written(world)["support", "threshold/memory/chunks"]
    assert row.value == "report" and row.detail["serving"] == "codes_first"
    assert row.detail["recommended"] == [] and row.detail["cost"] is None
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert report_app.advice_text(entry).endswith(NO_RECOMMENDATION["chunks"])


def test_the_memory_chunks_scope_counts_the_chunk_legs_of_the_ledger(world: World) -> None:
    """Each memory search notes its chunk leg as the `chunks` scope: past the fewest reads
    that give a measured rate, the scope's rate is the ledger's, as its scan CPU share is,
    and the legs a filter kept from a graph give its filtered share."""
    world.sizes = [store.Sized("memory", "acme", "support", "chunks", 984_400, graphed=False)]
    world.legs = [
        ("acme", leg("support", "memory", "chunks", "codes_first"), 150),
        ("acme", leg("support", "memory", "chunks", "codes_first", "filtered"), 50),
        ("acme", leg("support", "memory", "shared", "codes_first"), 200),
    ]
    run(world)
    row = written(world)["support", "threshold/memory/chunks"]
    assert (row.detail["reads"], row.detail["rate_source"]) == (200, "ledger")
    assert row.detail["filtered_share"] == 0.25


def test_the_memory_chunks_graph_is_judged_on_its_own_table_and_never_not_helping(
    world: World,
) -> None:
    """While a memory scope asks for a graph the `chunks` scope reads the chunk graph once
    its own build is ready: it is judged on that graph's rows and parts and the chunk
    index's build states, and told no method. A chunk graph below half the graph minimum
    is never not helping: only a set of the scopes it follows changes it."""
    chunks_build = methods.slot("build", "memory", "chunks")
    world.values[True] = SlotValues(
        {("support", "method/memory/private"): "hnsw", ("support", chunks_build): "ready"}
    )
    world.sizes = [store.Sized("memory", "acme", "support", "chunks", 1_123_500, graphed=False)]
    chunk_graph = MEMORY_CHUNK_INDEX.index_table
    world.graphs = {(chunk_graph, "acme", "support", "chunks"): store.Graph(90_000, 2_450)}
    run(world)
    row = written(world)["support", "threshold/memory/chunks"]
    assert (row.value, row.detail["serving"], row.detail["binding"]) == (
        "report",
        "hnsw",
        "graph_parts",
    )
    assert row.detail["scope_vectors"] == 90_000 and row.detail["recommended"] == []
    hurt = written(world, store.NOT_HELPING)["support", "not_helping/memory/chunks"]
    assert hurt.value == "clear" and world.build_states_read == [MEMORY_CHUNK_INDEX]


def test_the_memory_chunks_scope_serving_ivf_reads_its_own_generation(world: World) -> None:
    """The `chunks` scope serves its chunk copy's clusters once their own build is ready,
    at the generation of its own `generation` row."""
    build = methods.slot("build", "memory", "chunks")
    generation = methods.slot("generation", "memory", "chunks")
    gen = methods.generation_value(2, "a1b2c3d4")
    rows = {
        ("support", "method/memory/private"): "ivf",
        ("support", build): "ready",
        ("support", generation): gen,
    }
    world.values[True] = SlotValues(rows, clustered=[("support", build)])
    world.generations = [
        {"org": "acme", "namespace": "support", "slot": generation, "value": gen}
        | {"detail": {"clusters": 80}, "table": MEMORY_INDEX.state_table}
    ]
    world.sizes = [store.Sized("memory", "acme", "support", "chunks", 1_123_500, graphed=False)]
    run(world)
    row = written(world)["support", "threshold/memory/chunks"]
    # 64 probes of 80 clusters of 1,123,500 rows: 0.84 of the threshold.
    assert (row.value, row.detail["serving"], row.detail["share"]) == ("report", "ivf", 0.84)
    assert row.detail["recommended"] == [] and world.generations_read == [[generation]]


def test_a_graph_moving_between_tables_counts_once(world: World) -> None:
    """A document namespace's index is in two graph tables while it moves: the scope is
    judged on the one its graph slot names, never on both."""
    tables = DOCUMENT_INDEX.tables
    world.values[False] = SlotValues(
        {
            ("big", "method"): "hnsw",
            ("big", "build"): "ready",
            ("big", graph_slot("documents")): tables[1],
        }
    )
    world.sizes = [store.Sized("documents", "acme", "big", "", 900_000, graphed=True)]
    world.graphs = {
        (tables[0], "acme", "big", ""): store.Graph(900_000, 1_500),
        (tables[1], "acme", "big", ""): store.Graph(900_000, 2_100),
    }
    run(world)
    row = written(world)["big", "threshold/documents/"]
    # 2,100 parts of a 2,500-part budget; with the other table's, it would read over.
    assert (row.value, row.detail["binding"], row.detail["share"]) == (
        "report",
        "graph_parts",
        0.84,
    )
    assert row.detail["scope_vectors"] == 900_000


def test_the_size_read_marks_the_scopes_no_set_gives_a_graph() -> None:
    """Memory chunks follow the memory scopes, so no set gives them a graph; a class's
    scope is graphed whichever of its tables holds the most rows, a conversation
    namespace's session summaries among them."""

    class _Sizes:
        async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
            for table, scope, rows in (
                ("memory_chunks", "chunks", 7),
                ("memory_embeddings", "shared", 7),
                ("conversation_embeddings", "", 3),
                ("session_summaries", "", 9),
            ):
                if f"FROM loom.{table} " in sql:
                    return [{"org": "acme", "namespace": "support", "scope": scope, "rows": rows}]
            return []

    sized = asyncio.run(store.scope_rows(model="m", ch=_Sizes()))  # type: ignore[arg-type]
    assert {(s.cls, s.scope, s.rows, s.graphed) for s in sized} == {
        ("memory", "chunks", 7, False),
        ("memory", "shared", 7, True),
        ("conversations", "", 9, True),
    }


def test_a_graph_whose_reads_are_mostly_filtered_is_not_helping(world: World) -> None:
    world.values[False] = SlotValues({("big", "method"): "hnsw", ("big", "build"): "ready"})
    world.sizes = [store.Sized("documents", "acme", "big", "", 900_000, graphed=True)]
    world.graphs = {(DOCUMENT_INDEX.index_table, "acme", "big", ""): store.Graph(900_000, 12)}
    # The filtered reads the graph sent to the scan, and those it served.
    world.legs = [
        ("acme", leg("big", "documents", "", "codes_first", "filtered", "filtered"), 80),
        ("acme", leg("big", "documents", "", "hnsw"), 20),
    ]
    run(world)
    row = written(world, store.NOT_HELPING)["big", "not_helping/documents/"]
    assert row.value == "open"
    assert row.detail["filtered_share"] == 0.8 and row.detail["rate_source"] == "ledger"
    assert row.detail["binding"] == "filtered_share" and row.detail["recommended"] == [
        "codes_first"
    ]
    levels = thresholds.levels()
    assert levels is not None and levels.not_helping["documents"] == 1


def test_a_graph_not_helping_on_a_column_without_a_codec_is_told_the_exact_scan(
    world: World,
) -> None:
    """`brute_force` reads as the class's scan, `exact` where the vector column carries no
    codec: a graph whose reads are mostly filtered is told that scan."""
    codes_state.set_coded(set())
    world.values[False] = SlotValues({("big", "method"): "hnsw", ("big", "build"): "ready"})
    world.sizes = [store.Sized("documents", "acme", "big", "", 900_000, graphed=True)]
    world.graphs = {(DOCUMENT_INDEX.index_table, "acme", "big", ""): store.Graph(900_000, 12)}
    world.legs = [
        ("acme", leg("big", "documents", "", "exact", "filtered", "filtered"), 80),
        ("acme", leg("big", "documents", "", "hnsw"), 20),
    ]
    run(world)
    row = written(world, store.NOT_HELPING)["big", "not_helping/documents/"]
    assert row.value == "open" and row.detail["recommended"] == ["exact"]
    assert written(world)["big", "threshold/documents/"].value == "clear"


def test_a_scope_serving_ivf_is_judged_by_its_generations_clusters_and_probes(
    world: World,
) -> None:
    """The `generation` row of the generation a scope reads records its clusters and the
    probes its build's recall check settled on; a read takes the larger of those and the
    settings'. A scope at the router's cap binds `ivf_clusters`, and none is told the
    method it serves."""
    gen = methods.generation_value(3, "a1b2c3d4")
    world.values[False] = SlotValues(
        {
            (ns, slot): value
            for ns in ("big", "wide")
            for slot, value in (("method", "ivf"), ("build", "ready"), ("generation", gen))
        }
    )
    slot = methods.GENERATION_SLOT
    world.generations = [
        {
            "org": "acme",
            "namespace": "big",
            "slot": slot,
            "value": gen,
            "detail": {"clusters": 1_000, "probes": 80},
        },
        {"org": "acme", "namespace": "wide", "slot": slot, "value": gen}
        | {"detail": {"clusters": 32_768}},
    ]
    world.sizes = [
        store.Sized("documents", "acme", "big", "", 22_000_000, graphed=True),
        store.Sized("documents", "acme", "wide", "", 400_000_000, graphed=True),
    ]
    assert run(world)["listed"] == 2 and world.generations_read == [[slot]]
    big = written(world)["big", "threshold/documents/"]
    # 80 probes of 1,000 clusters of 22,000,000 rows: 0.64 at the settings' 64.
    assert (big.value, big.detail["binding"], big.detail["share"]) == ("report", "vector_rows", 0.8)
    wide = written(world)["wide", "threshold/documents/"]
    assert (wide.value, wide.detail["binding"], wide.detail["share"]) == (
        "over",
        "ivf_clusters",
        1.0,
    )
    assert "ivf" not in big.detail["recommended"] + wide.detail["recommended"]
    levels = thresholds.levels()
    assert levels is not None and levels.share["documents", "ivf"] == 1.0


def test_a_documents_namespace_past_its_scan_threshold_is_told_ivf_where_a_graph_would_not_fit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the scan threshold a build clusters the copy: `ivf` comes after a graph the
    budget refuses, with the clusters' estimate as its cost. A deployment that refuses
    the set of `ivf` too, while a process is below the set's migration or with its router
    past the budget beside the graphs already held, is not told it, and a pass with no
    scope serving `ivf` reads no `generation` row."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "hnsw")
    # The other namespaces' graphs leave 1 GiB of the budget: too little for the graph of
    # the namespace's live chunks, room for the router.
    world.graph_bytes = HeldBytes(63 * 1024**3, 0, 0)
    world.sizes = [store.Sized("documents", "acme", "big", "", 3_000_000, graphed=True)]
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.value, row.detail["recommended"]) == ("over", ["ivf"])
    assert row.detail["graph_refused"] == "memory_budget"
    # 300 clusters of 1,024 float32 dimensions, nothing more on disk.
    assert row.detail["cost"]["memory_bytes"] == 300 * 1024 * 4
    assert row.detail["cost"]["storage_bytes"] == 0 and world.generations_read == []
    # One weigh of the namespace's build unit serves the graph and the router.
    assert world.budget_read == [("acme", "big")]
    for held, fleet, why in (
        (HeldBytes(63 * 1024**3, 0, 0), False, "fleet_upgrading"),
        (HeldBytes(64 * 1024**3, 0, 0), True, "memory_budget"),
    ):
        world.written, world.graph_bytes, world.fleet = [], held, fleet
        run(world)
        row = written(world)["big", "threshold/documents/"]
        assert (row.detail["recommended"], row.detail["graph_refused"]) == ([], why)


def test_a_documents_namespace_on_the_default_clusters_is_judged_on_its_scan(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search reads clusters only for a `method` row that names `ivf`: a namespace that
    follows an `ivf` class default is scanned, even with a generation an earlier row left.
    Past its threshold it is judged on the scan and told `ivf`, which a set clusters."""
    monkeypatch.setattr(settings, "vector_method_default_documents", "ivf")
    gen = methods.generation_value(3, "a1b2c3d4")
    world.values[False] = SlotValues({("left", "generation"): gen})
    world.sizes = [
        store.Sized("documents", "acme", name, "", 3_000_000, graphed=True)
        for name in ("big", "left")
    ]
    run(world)
    for name in ("big", "left"):
        row = written(world)[name, "threshold/documents/"]
        assert (row.value, row.detail["binding"], row.detail["share"]) == (
            "over",
            "vector_rows",
            1.3636,
        )
        assert (row.detail["configured"], row.detail["serving"]) == ("ivf", "codes_first")
        assert row.detail["recommended"] == ["hnsw", "ivf"]
    assert world.generations_read == []
    world.slots = world.slot_rows()
    entry = asyncio.run(report_app.rows("acme", None))[0]
    assert report_app.advice_text(entry).startswith("136% of the codes_first row threshold")


@pytest.mark.parametrize("to_scan", [False, True])
def test_a_namespace_moving_from_its_graph_names_the_move_until_its_check_passes(
    world: World, monkeypatch: pytest.MonkeyPatch, to_scan: bool
) -> None:
    """A set of `ivf` or of the scan over a serving graph is a move: the graph serves until
    the move's recall check passes, and a set of the target changes nothing meanwhile. The
    scope is judged on the graph and told nothing, its entry naming the move; a failed
    move is judged as any other, so it is told `ivf` where its clusters help."""
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 8 * 1024**3)
    target = methods.class_scan("documents") if to_scan else "ivf"
    key = ("big", "build")
    moving = {key: Move(target, "hnsw")}

    def held(build: str) -> SlotValues:
        rows = {("big", "method"): target, key: build}
        return SlotValues(rows, serving_graphs=[key], moves=moving)

    world.values[False] = held("verifying")
    world.sizes = [store.Sized("documents", "acme", "big", "", 5_000_000, graphed=True)]
    world.graphs = {(DOCUMENT_INDEX.index_table, "acme", "big", ""): store.Graph(5_000_000, 5)}
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.value, row.detail["configured"], row.detail["serving"]) == (
        "report",
        target,
        "hnsw",
    )
    assert (row.detail["recommended"], row.detail["pending_build"]) == ([], "moving")
    assert row.detail["cost"] is None
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert report_app.advice_text(entry).endswith(NO_RECOMMENDATION["moving"])
    world.written = []
    world.values[False] = held("failed")
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.detail["recommended"], row.detail["pending_build"]) == (["ivf"], None)


def test_a_graph_past_its_memory_share_is_told_ivf(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace whose graph serves past the org's share of the index memory, with rows
    past the scan threshold, would read below its threshold on `ivf`: it is told `ivf`,
    whose move keeps the graph serving until its recall check passes."""
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 8 * 1024**3)
    world.values[False] = SlotValues({("big", "method"): "hnsw", ("big", "build"): "ready"})
    world.sizes = [store.Sized("documents", "acme", "big", "", 5_000_000, graphed=True)]
    world.graphs = {(DOCUMENT_INDEX.index_table, "acme", "big", ""): store.Graph(5_000_000, 5)}
    run(world)
    row = written(world)["big", "threshold/documents/"]
    assert (row.value, row.detail["binding"]) == ("report", "graph_memory")
    assert row.detail["recommended"] == ["ivf"] and row.detail["cost"]["storage_bytes"] == 0
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert report_app.advice_text(entry).endswith("recommended: ivf")


def test_a_class_scope_reads_its_method_from_its_own_index(world: World) -> None:
    """The code class's method rows live in its own state table: a documents `method` row
    of the same namespace says nothing of its code scope. Its graph is priced by the rows
    its class build copies, at its own index's width."""
    world.values[False] = SlotValues({("api-main", "method"): "hnsw"})
    world.sizes = [store.Sized("code", "acme", "api-main", "", 1_500_000, graphed=True)]
    run(world)
    row = written(world)["api-main", "threshold/code/"]
    scan = methods.class_scan("code")
    assert (row.detail["configured"], row.detail["serving"]) == (scan, scan)
    assert row.detail["recommended"] == ["hnsw"]
    assert world.class_read == [("code", "acme", "api-main")]
    world.slots, world.written = world.slot_rows(), []
    code_state = state_spec("code").state_table
    world.class_values[code_state] = SlotValues(
        {("api-main", "method"): "hnsw", ("api-main", "build"): "building"}
    )
    run(world)
    row = written(world)["api-main", "threshold/code/"]
    assert (row.detail["configured"], row.detail["pending_build"]) == ("hnsw", "building")
    assert row.detail["recommended"] == []


def test_a_class_graph_is_judged_by_its_own_table_and_counts_its_agents_reads(
    world: World,
) -> None:
    """A conversations namespace whose graph serves is judged on the rows and parts of its
    class's graph table: 2,450 parts of a 2,500-part budget is past the report share. One
    build fills every agent's partition, so the reads of an agent's scope count as the
    namespace's: 80 of its 100 reads were filtered, and the graph is not helping."""
    chat = state_spec("conversations").state_table
    world.class_values[chat] = SlotValues({("chat", "method"): "hnsw", ("chat", "build"): "ready"})
    world.sizes = [store.Sized("conversations", "acme", "chat", "", 400_000, graphed=True)]
    chat_graph = state_spec("conversations").index_table
    world.graphs = {(chat_graph, "acme", "chat", ""): store.Graph(300_000, 2_450)}
    world.legs = [
        (
            "acme",
            leg("chat", "conversations", "agent:a", "codes_first", "filtered", "filtered"),
            80,
        ),
        ("acme", leg("chat", "conversations", "agent:b", "hnsw"), 20),
    ]
    run(world)
    row = written(world)["chat", "threshold/conversations/"]
    assert (row.value, row.detail["serving"], row.detail["binding"]) == (
        "report",
        "hnsw",
        "graph_parts",
    )
    assert (row.detail["share"], row.detail["scope_vectors"]) == (0.98, 300_000)
    assert (row.detail["reads"], row.detail["filtered_share"]) == (100, 0.8)
    assert written(world, store.NOT_HELPING)["chat", "not_helping/conversations/"].value == "open"
    assert world.class_read == []  # a scope its graph serves is told no new graph


def test_the_gauge_levels_lapse_once_no_pass_completes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process whose passes stop completing stops reporting its last levels after three
    intervals, as the report reads the watch as stale."""
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]
    run(world)
    found = thresholds.levels()
    assert found is not None and found.share["memory", "codes_first"] == 0.92
    later = found.at + thresholds.FRESH_S + 1  # past the rounding of the sum
    monkeypatch.setattr(thresholds.time, "monotonic", lambda: later)
    assert thresholds.levels() is None


def test_gauge_levels_expire_at_the_deadline_on_a_fractional_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Subtracting this start from its deadline rounds down by one tick.
    levels = thresholds.Levels({}, {}, {}, at=512.1)
    monkeypatch.setattr(thresholds, "_levels", levels)
    deadline = levels.at + thresholds.FRESH_S
    now = math.nextafter(deadline, -math.inf)
    monkeypatch.setattr(thresholds.time, "monotonic", lambda: now)
    assert thresholds.levels() is levels
    now = deadline
    assert thresholds.levels() is None


def test_a_mirror_is_reported_under_its_owner_and_its_slots_stay_under_its_own_name(
    world: World,
) -> None:
    world.owners = {("acme", MIRROR): "handbook"}
    world.sizes = [store.Sized("documents", "acme", MIRROR, "", 2_100_000, graphed=True)]
    run(world)
    row = written(world)[MIRROR, "threshold/documents/"]
    assert row.value == "report"
    assert row.detail["scope"] == "mirror" and row.detail["scope_kind"] == "mirror"
    assert row.detail["recommended"] == [] and row.detail["cost"] is None
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", None))
    assert (entry.namespace, entry.scope) == ("handbook", "mirror")
    # A mirror the registry wrote deleted, or names no owner for, is left out.
    world.owners = {}
    assert asyncio.run(report_app.rows("acme", None)) == []


def test_an_owners_mirrors_are_one_entry_the_most_pressing_of_theirs(
    world: World, fresh_watch: None
) -> None:
    """Two mirrors of one namespace share its address: the report, the incidents and the
    cursor read one entry, the mirror furthest past its threshold."""
    other = "acl-89abcdef0123456789abcdef"
    world.owners = {("acme", MIRROR): "handbook", ("acme", other): "handbook"}
    world.sizes = [
        store.Sized("documents", "acme", MIRROR, "", 1_900_000, graphed=True),
        store.Sized("documents", "acme", other, "", 2_300_000, graphed=True),
    ]
    assert run(world)["listed"] == 2
    (entry,) = _report(world, org="acme").entries
    assert (entry.namespace, entry.scope, entry.threshold_state) == ("handbook", "mirror", "over")
    assert entry.scope_vectors == 2_300_000


def test_a_mirror_without_a_live_owner_is_not_judged(world: World) -> None:
    world.sizes = [store.Sized("documents", "acme", MIRROR, "", 2_100_000, graphed=True)]
    assert run(world)["scopes"] == 0


def test_a_shadow_is_reported_under_its_target_with_scope_derived(world: World) -> None:
    world.sizes = [
        store.Sized("memory", "acme", "support~derived", "shared", 1_000_000, graphed=True)
    ]
    run(world)
    row = written(world)["support", "threshold/memory/derived"]
    assert row.detail["scope_kind"] == "derived" and "hnsw" not in row.detail["recommended"]
    assert not any("~" in w.namespace for w in world.written)


def test_a_documents_shadow_is_judged_on_the_scan_of_its_copy_and_told_no_method(
    world: World, fresh_watch: None
) -> None:
    """The documents copy holds a shadow's chunks, so its scope serves the copy's
    `codes_first`: the report share of the exact threshold leaves it unlisted, and past
    that share of the scan threshold it is judged on `codes_first` and told no method."""
    codes_state.set_coded({"loom.chunk_ivf.embedding"})
    assert methods.shadow_scan("documents") == methods.class_scan("documents") == "codes_first"
    slot = "support", "threshold/documents/derived"
    exact, scan = (int(0.9 * f("documents")) for f in (thresholds.exact_rows, thresholds.scan_rows))
    assert exact < scan
    world.sizes = [store.Sized("documents", "acme", "support~derived", "", exact, graphed=False)]
    run(world)
    assert slot not in written(world)
    world.sizes = [store.Sized("documents", "acme", "support~derived", "", scan, graphed=False)]
    run(world)
    row = written(world)[slot]
    assert (row.detail["configured"], row.detail["serving"]) == ("codes_first", "codes_first")
    assert (row.value, row.detail["share"], row.detail["binding"]) == (
        "report",
        0.9,
        "vector_rows",
    )
    assert row.detail["recommended"] == []
    (entry,) = _report(world, org="acme").entries
    assert (entry.scope, entry.serving, entry.recommended) == ("derived", "codes_first", [])


SHADOW = ("acme", "support~derived")


def _shadow(world: World, sets: dict[int, int]) -> None:
    """A documents shadow of `support` whose copy holds `sets` (rows by label set)."""
    codes_state.set_coded({"loom.chunk_ivf.embedding"})
    world.set_rows = {SHADOW: sets}
    world.sizes = [store.Sized("documents", *SHADOW, "", sum(sets.values()), graphed=False)]


@pytest.mark.parametrize(
    ("sets", "runs", "state", "share"),
    [
        ({0: 200_000, 1: 3_000_000}, [[1, 1, 300]], None, None),
        ({0: 2_000_000, 1: 3_000_000}, [[1, 1, 300]], "over", 1.2727),
        ({0: 200_000, 1: 3_000_000, 2: 3_000_000}, [[1, 1, 300], [2, 301, 600]], "report", 0.8182),
    ],
)
def test_a_clustered_shadow_is_judged_by_its_targets_generation_row(
    world: World,
    sets: dict[int, int],
    runs: list[list[int]],
    state: str | None,
    share: float | None,
) -> None:
    """A documents shadow serving `ivf` is judged by the runs of clusters and the probes
    its target's `generation/documents/derived` row records, each set no cluster takes
    read whole beside them: a set of 3,000,000 rows in 300 clusters read at 80 probes
    takes 800,000 rows, under the report share beside 200,000 rows of set 0 and over the
    threshold beside 2,000,000. A read routes its probes within each clustered set, so
    two such sets take 800,000 rows each."""
    gen = methods.generation_value(3, "a1b2c3d4")
    world.values[False] = SlotValues(
        {
            ("support", methods.SHADOW_METHOD_SLOT): "ivf",
            ("support", methods.SHADOW_BUILD_SLOT): "ready",
            ("support", methods.SHADOW_GENERATION_SLOT): gen,
        }
    )
    world.generations = [
        {
            "org": "acme",
            "namespace": "support",
            "slot": methods.SHADOW_GENERATION_SLOT,
            "value": gen,
            "detail": {"clusters": 300 * len(runs), "probes": 80, "sets": runs},
        }
    ]
    _shadow(world, sets)

    run(world)

    assert world.generations_read == [[methods.SHADOW_GENERATION_SLOT]]
    assert world.set_rows_read == [SHADOW]
    row = written(world).get(("support", "threshold/documents/derived"))
    if state is None:
        assert row is None
        return
    assert row is not None and row.detail["serving"] == "ivf"
    assert (row.value, row.detail["binding"], row.detail["share"]) == (state, "vector_rows", share)
    assert row.detail["recommended"] == []


@pytest.mark.parametrize(
    ("sets", "told"),
    [
        ({0: 200_000, 1: 3_000_000}, True),
        # No label set holds the 2,200,000-row threshold: no set takes clusters.
        ({0: 200_000, 1: 1_500_000, 2: 1_500_000}, False),
        # Set 0, which every read takes whole, holds more than the threshold.
        ({0: 2_500_000, 1: 3_000_000}, False),
    ],
)
def test_a_documents_shadow_past_its_scan_threshold_is_told_ivf_by_its_label_sets(
    world: World, sets: dict[int, int], told: bool
) -> None:
    """A documents shadow past its scan threshold is told `ivf` where a build of its label
    sets brings a read under the report share, priced on the clusters of each set that
    holds the threshold; not where none does, nor where its set 0 alone passes it."""
    _shadow(world, sets)

    run(world)

    row = written(world)["support", "threshold/documents/derived"]
    assert (row.value, row.detail["serving"]) == ("over", "codes_first")
    assert row.detail["recommended"] == (["ivf"] if told else [])
    if told:
        # 300 clusters of set 1's 3,000,000 rows, of 1,024 float32 dimensions.
        assert row.detail["cost"]["memory_bytes"] == 300 * 1024 * 4
    assert world.generations_read == [] and world.set_rows_read == [SHADOW]


def test_a_documents_shadow_is_not_told_ivf_while_a_process_drops_no_clusters(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set of a shadow's `ivf` waits for every process to run the migration from which
    an erasure drops its clusters: until then the shadow is told nothing and names
    `fleet_upgrading`, while the class's own migrations are run."""
    asked: list[int] = []

    async def fleet(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return migration != SHADOW_CLUSTERS_MIGRATION

    monkeypatch.setattr(watch, "fleet_at", fleet)
    _shadow(world, {0: 200_000, 1: 3_000_000})

    run(world)

    row = written(world)["support", "threshold/documents/derived"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == ([], "fleet_upgrading")
    assert SHADOW_CLUSTERS_MIGRATION in asked


def test_memorys_derived_scope_is_told_no_method_below_its_scan_threshold(
    world: World, fresh_watch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under an `exact` memory default, a memory shadow with no method row serves the
    exact scan that is its own: past its exact threshold and below its scan threshold,
    where a build trains no clusters, it is told no method, and its status and report say
    why with the sentence of a scope no phase or refusal holds back."""
    monkeypatch.setattr(settings, "vector_method_default_memory", "exact")
    rows = int(0.9 * thresholds.exact_rows("memory"))
    world.sizes = [store.Sized("memory", "acme", "support~derived", "shared", rows, graphed=True)]
    run(world)
    slots = {r.slot.partition("/")[0]: r for r in world.slot_rows() if r.slot.endswith("/derived")}
    held = report_app.scope_threshold(slots)
    assert held is not None
    assert (held.threshold_state, held.evaluated_method, held.recommended) == (
        "report",
        "exact",
        [],
    )
    (entry,) = _report(world, org="acme").entries
    assert entry.recommended == []
    assert (
        no_recommendation(entry.scope, entry.pending_build, entry.graph_refused)
        == (NO_RECOMMENDATION["other"])
    )


MEMORY_SHADOW_SETS = {0: 100_000, 1: 1_500_000}


def _memory_shadow(world: World, sets: dict[int, int]) -> None:
    """A memory shadow of `support` whose build copies `sets` (rows by label set), every
    one of its memories shared."""
    world.set_rows = {SHADOW: sets}
    world.sizes = [store.Sized("memory", *SHADOW, "shared", sum(sets.values()), graphed=True)]


def test_a_memory_shadow_past_its_scan_threshold_is_told_ivf_by_its_label_sets(
    world: World,
) -> None:
    """A memory shadow past its scan threshold is told `ivf` by the rows each label set
    of it takes once its build copies them, read from its memories, which no copy holds
    yet: 150 clusters of set 1's 1,500,000 rows, read at the settings' probes beside set
    0 read whole, bring a read under the report share. Its method is its target's scope
    `derived`, which no row sets: its scan."""
    _memory_shadow(world, MEMORY_SHADOW_SETS)

    run(world)

    row = written(world)["support", "threshold/memory/derived"]
    assert (row.value, row.detail["serving"]) == ("over", methods.shadow_scan("memory"))
    assert row.detail["recommended"] == ["ivf"]
    # 150 clusters of 1,024 float32 dimensions.
    assert row.detail["cost"]["memory_bytes"] == 150 * 1024 * 4
    assert world.generations_read == [] and world.set_rows_read == []
    assert world.source_rows_read == [SHADOW]


def test_a_memory_shadow_is_not_told_ivf_while_a_process_copies_no_shadow_memories(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set of a memory shadow's `ivf` waits for every process to run the migration from
    which every writer copies a shadow's memories: until then the shadow is told nothing
    and names `fleet_upgrading`."""
    asked: list[int] = []

    async def fleet(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return migration != MEMORY_SHADOW_MIGRATION

    monkeypatch.setattr(watch, "fleet_at", fleet)
    _memory_shadow(world, MEMORY_SHADOW_SETS)

    run(world)

    row = written(world)["support", "threshold/memory/derived"]
    assert (row.detail["recommended"], row.detail["graph_refused"]) == ([], "fleet_upgrading")
    assert MEMORY_SHADOW_MIGRATION in asked and SHADOW_CLUSTERS_MIGRATION not in asked


def test_a_clustered_memory_shadow_is_judged_by_its_targets_derived_rows(world: World) -> None:
    """A memory shadow serving `ivf` is read as its target's scope `derived`: its method,
    build and generation rows, whose runs of clusters and probes judge it, and its label
    sets' rows read from the copy its build filled, not from its memories. 150 clusters
    of set 1's 1,500,000 rows read at 80 probes take 800,000 rows, and set 0, which no
    cluster takes, 1,000,000 more: over the scan threshold."""
    gen = methods.generation_value(3, "a1b2c3d4")
    world.values[True] = SlotValues(
        {
            ("support", methods.MEMORY_SHADOW_METHOD_SLOT): "ivf",
            ("support", methods.MEMORY_SHADOW_BUILD_SLOT): "ready",
            ("support", methods.MEMORY_SHADOW_GENERATION_SLOT): gen,
        },
        clustered=[("support", methods.MEMORY_SHADOW_BUILD_SLOT)],
    )
    world.generations = [
        {
            "org": "acme",
            "namespace": "support",
            "slot": methods.MEMORY_SHADOW_GENERATION_SLOT,
            "value": gen,
            "detail": {"clusters": 150, "probes": 80, "sets": [[1, 1, 150]]},
            "table": MEMORY_INDEX.state_table,
        }
    ]
    _memory_shadow(world, {0: 1_000_000, 1: 1_500_000})

    run(world)

    assert world.generations_read == [[methods.MEMORY_SHADOW_GENERATION_SLOT]]
    assert (world.set_rows_read, world.source_rows_read) == ([SHADOW], [])
    row = written(world)["support", "threshold/memory/derived"]
    assert (row.value, row.detail["serving"], row.detail["share"]) == ("over", "ivf", 1.6822)
    assert row.detail["recommended"] == []


def test_the_conflict_check_reads_on_the_private_scope(world: World) -> None:
    world.sizes = [
        store.Sized("memory", "acme", "support", "private", 100_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 100_000, graphed=True),
    ]
    world.conflicts = {("acme", "support"): 224.0}
    run(world)
    rows = written(world)
    assert rows["support", "threshold/memory/private"].detail["binding"] == "conflict_scan"
    assert ("support", "threshold/memory/shared") not in rows


def test_the_lease_is_held_and_a_pass_that_stands_aside_reads_nothing(world: World) -> None:
    world.sizes = [store.Sized("memory", "acme", "support", "shared", 984_400, graphed=True)]
    world.held = False
    assert run(world) == {}
    assert world.leases == ["vector_method_watch"] and world.written == []
    assert thresholds.levels() is None


def test_run_pass_tags_its_queries(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    tags: list[str] = []
    monkeypatch.setattr(watch, "set_query_tag", tags.append)
    asyncio.run(watch.run_pass())
    assert tags == ["worker.knowledge_vector_method_watch"]


def test_a_code_entry_carries_its_repository_and_branch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from server.code.app.index import repo_registry

    async def repos(**_: Any) -> list[Any]:
        return [
            SimpleNamespace(org="acme", namespace="api-main", repo="acme/api", git_branch="main")
        ]

    monkeypatch.setattr(repo_registry, "refresh_db_repos", repos)
    world.sizes = [store.Sized("code", "acme", "api-main", "", 1_000_000, graphed=False)]
    run(world)
    world.slots = world.slot_rows()
    (entry,) = asyncio.run(report_app.rows("acme", "code"))
    assert entry.label == "acme/api@main"


def _report(world: World, **kw: Any) -> Any:
    world.slots = world.slot_rows()
    return asyncio.run(report_app.handle_vector_search_report(VectorSearchReportInput(**kw)))


@pytest.fixture
def fresh_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def newest(*_: Any, **__: Any) -> tuple[datetime | None, str]:
        return datetime.now(UTC), ""

    monkeypatch.setattr(report_app.status_store, "newest_pass", newest)


def test_the_report_ranks_by_scan_cpu_share_and_pages_with_a_bound_cursor(
    world: World, fresh_watch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sizes = [
        store.Sized("memory", "acme", n, "shared", rows, graphed=True)
        for n, rows in (("a", 900_000), ("b", 1_000_000), ("c", 950_000))
    ]
    world.legs = [("acme", leg("b", "memory", "shared", "codes_first"), 7200)]
    run(world)
    first = _report(world, org="acme", page_size=2)
    assert [e.namespace for e in first.entries] == ["b", "c"]
    assert first.next_cursor and first.report_share == settings.vector_method_report_share
    rest = _report(world, org="acme", page_size=2, cursor=first.next_cursor)
    assert [e.namespace for e in rest.entries] == ["a"] and rest.next_cursor is None
    with pytest.raises(Exception, match="cursor"):
        _report(world, org="acme", page_size=2, cursor=first.next_cursor, vector_class="code")


def test_a_scan_cpu_tie_is_ranked_by_share(world: World, fresh_watch: None) -> None:
    """Scopes whose scan CPU shares round down to one value rank by their share, highest
    first, and the cursor carries both."""
    world.sizes = [
        store.Sized("memory", "acme", n, "shared", rows, graphed=True)
        for n, rows in (("a", 900_000), ("b", 1_000_000), ("c", 950_000))
    ]
    world.legs = [("acme", leg("b", "memory", "shared", "codes_first"), 100_000_000)]
    run(world)
    first = _report(world, org="acme", page_size=2)
    assert [(e.namespace, e.scan_cpu_share) for e in first.entries] == [("b", 0.9999), ("c", 0.0)]
    rest = _report(world, org="acme", page_size=2, cursor=first.next_cursor)
    assert [(e.namespace, e.scan_cpu_share) for e in rest.entries] == [("a", 0.0)]


def test_the_report_hides_a_restricted_namespace_with_its_mirror(
    world: World, fresh_watch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.owners = {("acme", MIRROR): "secret"}
    world.sizes = [
        store.Sized("documents", "acme", MIRROR, "", 2_100_000, graphed=True),
        store.Sized("memory", "acme", "open", "shared", 984_400, graphed=True),
    ]
    run(world)

    async def hidden(org: str) -> tuple[list[str], bool]:
        return ["secret"], False

    monkeypatch.setattr(report_app, "restricted_hidden", hidden)
    out = _report(world, org="acme")
    assert [e.namespace for e in out.entries] == ["open"]
    assert all(not e.namespace.startswith("acl-") for e in out.entries)


def test_the_op_refuses_every_org_and_names_the_platform_route(
    world: World, fresh_watch: None
) -> None:
    """Every org's report is a platform admin's read on its own route: the op refuses a call
    that names no org, whoever makes it."""
    with pytest.raises(AuthInsufficientError, match="/v1/admin/vector_search.report"):
        _report(world, org=None)


def test_a_platform_admin_reads_every_orgs_report_on_its_route(
    world: World, fresh_watch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bare platform-admin token reads every org's scopes on the platform route, ranked
    and paged as the op pages them, less an org that refuses it and a restricted namespace
    hidden from it."""
    from server.auth.jwt import AuthInfo
    from server.insights.app import admin_routes
    from server.operations.base import Role

    world.sizes = [
        store.Sized("memory", org, ns, "shared", rows, graphed=True)
        for org, ns, rows in (
            ("acme", "open", 950_000),
            ("acme", "secret", 984_400),
            ("globex", "open", 1_000_000),
            ("x", "open", 984_400),
        )
    ]
    run(world)
    world.slots = world.slot_rows()
    operator = AuthInfo(
        subject="sa:ops",
        org="ops",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    )
    asked: list[list[str]] = []

    async def admitted(info: Any, orgs: Any) -> list[str]:
        assert info is operator
        return sorted(set(orgs) - {"x"})

    async def hidden(info: Any, orgs: Any) -> list[tuple[str, str]]:
        asked.append(sorted(orgs))
        return [("acme", "secret")]

    monkeypatch.setattr(admin_routes, "admitted_orgs", admitted)
    monkeypatch.setattr(admin_routes, "hidden_namespaces", hidden)

    def read(**kw: Any) -> dict[str, Any]:
        return asyncio.run(
            admin_routes.admin_vector_search_report(VectorSearchReportInput(**kw), operator)
        )

    first = read(page_size=1)
    rest = read(page_size=1, cursor=first["next_cursor"])
    listed = [(e["org"], e["namespace"]) for e in first["entries"] + rest["entries"]]
    assert listed == [("globex", "open"), ("acme", "open")]
    assert rest["next_cursor"] is None and asked == [["acme", "globex"]] * 2


def test_an_unread_restricted_set_answers_no_entry(
    world: World, fresh_watch: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.sizes = [store.Sized("memory", "acme", "open", "shared", 984_400, graphed=True)]
    run(world)

    async def unread(org: str) -> tuple[list[str], bool]:
        return ["*"], False

    monkeypatch.setattr(report_app, "restricted_hidden", unread)
    with degradations.scoped():
        assert _report(world, org="acme").entries == []
        (note,) = degradations.current()
    assert "restricted_unread" in note


def test_a_watch_that_has_not_passed_lately_is_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    assert report_app.stale(None)
    assert report_app.stale(datetime.now(UTC) - timedelta(minutes=16))
    assert not report_app.stale(datetime.now(UTC) - timedelta(minutes=5))

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("store down")

    monkeypatch.setattr(report_app.status_store, "newest_pass", broken)
    assert asyncio.run(report_app.last_pass()) == (None, False)


def test_a_watch_stale_for_days_names_its_last_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """The newest pass the status store keeps is read whatever its age, so a watch that
    stopped days ago reads stale with the time it last ran, never as one that never ran."""
    ran = datetime.now(UTC) - timedelta(days=3)

    async def newest(worker: str, *, within: timedelta, **_: Any) -> tuple[datetime | None, str]:
        return (ran, "") if datetime.now(UTC) - ran <= within else (None, "")

    monkeypatch.setattr(report_app.status_store, "newest_pass", newest)
    assert asyncio.run(report_app.last_pass()) == (ran, True)
    assert report_app.stale(ran)


def test_reported_scopes_are_incidents_for_a_caller_that_reads_the_org_whole(
    world: World,
) -> None:
    from server.insights.app import incidents

    world.owners = {("acme", MIRROR): "handbook"}
    world.sizes = [
        store.Sized("documents", "acme", MIRROR, "", 2_100_000, graphed=True),
        store.Sized("memory", "acme", "support", "shared", 1_123_500, graphed=True),
    ]
    run(world)
    world.slots = world.slot_rows()
    entries = asyncio.run(incidents._vector_methods("acme"))
    found = {i.subject: i for i in incidents._vector_incidents(entries)}
    assert found["support/memory/shared"].severity == "error"
    assert found["support/memory/shared"].kind == "vector_method_threshold"
    assert found["support/memory/shared"].detail.endswith("; recommended: hnsw, ivf")
    mirror = found["handbook/documents/mirror"]
    assert mirror.severity == "warn" and "acl-" not in mirror.subject
    assert mirror.detail.endswith("mirrored sources keep compressed scan in this release.")


class _Inserts:
    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.rows.setdefault(table, []).extend(rows)


def _write(cls: Any, namespace: str = "support") -> ReportSlot:
    slot = store.slot(store.THRESHOLD, cls, "")
    return ReportSlot("acme", namespace, cls, slot, "report", '{"share":0.9}')


def test_the_slots_go_to_each_class_state_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _Inserts()
    writes = [_write("memory"), _write("code"), _write("documents")]
    asyncio.run(store.write_slots(writes, ch=ch))  # type: ignore[arg-type]
    (memory,) = ch.rows["loom.memory_vector_state"]
    (code,) = ch.rows["loom.code_vector_state"]
    (documents,) = ch.rows["loom.chunk_vector_state"]
    assert memory["actor"] == code["actor"] == documents["actor"] == store.WATCH_ACTOR
    assert json.loads(code["detail"]) == {"share": 0.9}
    assert code["slot"] == "threshold/code/" and documents["slot"] == "threshold/documents/"


def test_under_postgres_the_document_state_rows_go_to_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    sent: list[tuple[Any, ...]] = []

    async def execute(sql: str, *args: Any) -> str:
        sent.append((sql, *args))
        return ""

    monkeypatch.setattr(pg, "execute", execute)
    ch = _Inserts()
    writes = [
        _write("documents"),
        _write("documents", "bad\x00name"),
        _write("memory"),
        _write("tracker"),
    ]
    asyncio.run(store.write_slots(writes, ch=ch))  # type: ignore[arg-type]
    assert sorted(ch.rows) == ["loom.memory_vector_state", "loom.tracker_vector_state"]
    ((sql, orgs, namespaces, slots, *_rest),) = sent
    assert sql == pg_state.WRITE_REPORT_SLOTS
    assert (orgs, namespaces, slots) == (["acme"], ["support"], ["threshold/documents/"])
    assert _rest[-1] == list(REPORT_KINDS)


def test_the_state_writer_refuses_an_index_slot() -> None:
    row = ReportSlot("acme", "support", "documents", "method", "hnsw", "{}")
    with pytest.raises(ValueError, match="its own slots"):
        asyncio.run(index_state.write_report_slots(DOCUMENT_INDEX, [row], actor="x"))

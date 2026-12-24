"""The copy back-fill (`server/knowledge/app/vector_copy_backfill.py`): the gate, the
order, the admission beside the index and cluster builds, the train-first choice, the
recall check of a trained copy, the repair check of a ready one, the clusters an erasure
forgets and the counts it reports, over fake stores and state rows.

A defect these fail on: a copy begun while a process of the fleet runs a build whose
erasure does not wait out the back-fill, or one never begun in a process that keeps no
replica list (the workers child); an order
that puts a namespace read less, or smaller, first, or one whose failed read fails the
pass or is read again every pass; more walks than the builds in flight, or than an org's
share, or a copy that an `hnsw` build of its org, or a memory build, does not count; a
namespace with no row left, or a walk of another model, that holds a slot; a repair that
begins a walk with no slot, or does not walk; a ready copy left unchecked while a walk
spends the pass; two trainings at once; a namespace trained that has no `hnsw` row, is
below the threshold, already has a generation, or runs with the builds off, also when
its walk began in the training phase before they changed; a training on a sample read
too late, or that keeps centroids it named past the erasure's wait; a walk that does not
copy by the generation it trained, or goes on by one an erasure deleted; a
copy of another model left ready; a trained copy whose generation serves without passing
its check, or stays after failing it, or serves after an erasure forgot it or deleted it;
a generation checked or served before its centroids are the means of the rows each id
holds, or moved to them outside the clusters lease, more than once for one generation,
or not again for one trained since; a serve while
another holder keeps the lease; a check that starts over each pass or runs with no slot
free; a ready copy missing rows left ready; a
repair check run more often than hourly, or a clean one that never moves on; an erasure
that leaves a trained generation named; a delete of centroids outside the `ivf` build's
journal path; and a gauge or doctor line that counts another state than the copy's row
says.
"""

from __future__ import annotations

import asyncio
import json
import time
import types
from collections import Counter
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core import governance_journal, instances
from server.core.governance_journal import GovernanceBypass
from server.core.vectors.index import budget, build, ivf, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_copy_backfill as backfill
from server.knowledge.app import (
    vector_copy_fill,
    vector_index_build,
    vector_ivf_build,
    vector_ivf_maintenance,
)
from server.knowledge.domain import vector_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_centroids
from server.knowledge.store import vector_copy as copy_repo
from server.memory.app import vector_index_build as memory_index_build
from server.settings import settings

MODEL = "m1"
COPY = "copy/documents"
GEN = "generation"
THRESHOLD = 1_000


class _Embedder:
    model_name = MODEL
    dim = 4


class _World:
    """The namespaces holding vectors and their searches, each one's state rows, and
    every call the back-fill made of the stores and the walk."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], int] = {}
        self.reads: dict[tuple[str, str], int] = {}
        # (org, namespace, slot) -> {"value", "detail"}
        self.slots: dict[tuple[str, str, str], dict[str, Any]] = {}
        # The `method` row of each namespace that holds one; one with none takes the
        # class default, `hnsw`.
        self.configured: dict[tuple[str, str], str] = {}
        self.gate = True  # every live replica of the fleet runs the gate migration
        self.off = False
        self.begun: list[tuple[str, str, str, str]] = []  # org, ns, phase, reason
        self.walked: list[tuple[str, str, int]] = []  # org, ns, generation copied by
        self.walk_leaves = vi.BACKFILLING
        self.trained: list[tuple[str, str]] = []
        self.missing = False
        self.since: list[datetime] = []
        self.rewritten: list[tuple[str, str, dict[str, Any], tuple[str, ...]]] = []
        self.served: list[tuple[str, str, int]] = []
        self.deleted_below: list[tuple[str, str, int]] = []
        self.verdict = "passed"
        # What each recall check began from, and what it reached.
        self.checks: list[tuple[int, int]] = []
        self.reached = (64, 40)
        # The `generation` rows emptied, with what each kept.
        self.cleared: list[tuple[str, str, dict[str, Any]]] = []
        # Whether the sample's read ends past its bound, whether writing its centroids
        # ends the erasure's wait, and how far the back-fill's clock has moved on.
        self.late = False
        self.slow_write = False
        self.clock_skip = 0.0
        # The rows each walk copies, and whether a namespace's generation is gone.
        self.gained: dict[tuple[str, str], int] = {}
        self.gone: set[tuple[str, str]] = set()
        # The live rows a namespace holds now, where they differ from the order's count.
        self.live: dict[tuple[str, str], int] = {}
        self.counted: list[tuple[str, str]] = []
        self.stamped: list[tuple[str, str, tuple[str, ...]]] = []
        # The trainings under way now, and the most there were at once.
        self.training = 0
        self.most_training = 0
        # The namespaces whose generation moved to the means of its members, whether
        # another holder keeps the clusters lease, and the namespaces it was taken for.
        self.members: list[tuple[str, str]] = []
        self.lease_held = False
        self.leased: list[tuple[str, str]] = []

    def slot(self, org: str, ns: str, slot: str = COPY) -> tuple[str, dict[str, Any]]:
        row = self.slots.get((org, ns, slot)) or {}
        return str(row.get("value") or ""), dict(row.get("detail") or {})

    # stores
    async def copy_namespaces(self, *, model: str, ch: Any = None) -> dict[Any, int]:
        return dict(self.rows)

    async def read_shares(self, *, days: int, ch: Any = None) -> dict[Any, int]:
        assert days == backfill.READ_SHARE_DAYS
        return dict(self.reads)

    async def chunk_rows(self, org: str, ns: str, *, model: str) -> int:
        self.counted.append((org, ns))
        return self.live.get((org, ns), self.rows.get((org, ns), 0))

    async def copy_rows(self, org: str, ns: str, *, model: str) -> int:
        return 0

    async def missing_since(self, org: str, ns: str, *, model: str, since: datetime) -> bool:
        self.since.append(since)
        return self.missing

    # the walk
    async def begin(self, org, ns, *, model, total, actor, phase="walk", reason=""):
        detail = {"phase": phase, "cursor": "", "copied": 0, "total": total, "model": model}
        self.slots[(org, ns, COPY)] = {"value": vi.BACKFILLING, "detail": detail}
        self.begun.append((org, ns, phase, reason))
        return detail

    async def advance(self, org, ns, detail, *, actor, stamp=()):
        if stamp:
            self.stamped.append((org, ns, tuple(stamp)))
        self.slots[(org, ns, COPY)] = {"value": vi.BACKFILLING, "detail": dict(detail)}
        return detail

    async def copy_state(self, org, ns):
        value, detail = self.slot(org, ns)
        return value, detail, 0

    async def walk(self, org, ns, *, model, cents, spent, before, actor, copied):
        self.walked.append((org, ns, 0 if cents is None else cents.generation))
        value, detail = self.slot(org, ns)
        if not await before(detail):
            return "waiting"
        rows = copied + self.gained.get((org, ns), 0)
        if self.walk_leaves == vi.READY:
            kept = {k: v for k, v in detail.items() if k in ("generation", "band")}
            detail = {"model": model, "copied": rows, **kept}
        else:
            detail = {**detail, "copied": rows}
        self.slots[(org, ns, COPY)] = {"value": self.walk_leaves, "detail": detail}
        return self.walk_leaves

    async def rewrite_ready(self, org, ns, detail, *, actor, stamp=()):
        self.rewritten.append((org, ns, dict(detail), tuple(stamp)))
        now = datetime.fromtimestamp(time.time() + self.clock_skip, UTC).replace(tzinfo=None)
        stamped = dict.fromkeys(stamp, now.isoformat(" ", "milliseconds"))
        self.slots[(org, ns, COPY)] = {"value": vi.READY, "detail": {**detail, **stamped}}

    # training and the check
    async def next_generation(self, org, ns, above=0):
        """Above every generation the namespace's rows name, from 5."""
        named = [
            int(r["detail"].get("generation") or 0)
            for (o, n, _slot), r in self.slots.items()
            if (o, n) == (org, ns)
        ]
        return max([4, above, *named]) + 1

    async def of_members(self, org, ns, *, model, dim, ids, capped, seed):
        self.members.append((org, ns))
        return vector_ivf_build.Trained(ids, np.eye(4, dtype=np.float32), [1, 1, 1, 1], capped, 4)

    @asynccontextmanager
    async def clusters_lease(self, org: str, ns: str, *, wait_s: float = 0.0):
        self.leased.append((org, ns))
        yield not self.lease_held

    async def has_generation(self, org, ns, cls, scope, generation):
        return (org, ns) not in self.gone

    async def train_sample(
        self, org, ns, *, model, dim, total, generation, from_copy, deadline, read_by
    ):
        assert from_copy is False
        assert read_by <= time.monotonic() + vector_copy_fill.INSERT_BY_SECONDS
        assert deadline == read_by + vi.COPY_TRAIN_SECONDS
        self.trained.append((org, ns))
        self.training += 1
        self.most_training = max(self.most_training, self.training)
        await asyncio.sleep(0)  # the sample's read: another turn runs meanwhile
        self.training -= 1
        if self.late:  # the sample's read ended past `read_by`
            return None
        ids = np.arange(1, 5, dtype=np.uint32)
        return vector_ivf_build.Trained(ids, np.eye(4, dtype=np.float32), [1, 1, 1, 1], "", 64)

    async def write_trained(self, org, ns, *, model, generation, trained):
        if self.slow_write:
            self.clock_skip = vi.COPY_FILL_LIMIT_SECONDS + 1
        return len(trained.ids)

    async def band_of(self, env, org, ns):
        return 16, ""

    async def latest_generation(self, org, ns, cls, scope):
        return 0 if (org, ns) in self.gone else 5

    async def read_generation(self, org, ns, cls, scope, *, model, generation):
        if (org, ns) in self.gone:
            return None
        return vector_centroids.Generation(
            ids=np.arange(1, 5, dtype=np.uint32),
            matrix=np.eye(4, dtype=np.float32),
            rows={1: 1, 2: 1, 3: 1, 4: 1},
        )

    async def cluster_sizes(self, org, ns, *, model):
        return {0: 3}

    async def check_recall(self, org, ns, cents, *, model, rows, detail, spent):
        assert rows == 3
        self.checks.append((detail.get("probes"), detail.get("codes_multiplier")))
        return vector_ivf_build.Recall(*self.reached, 0.97, 0.96, self.verdict)

    async def serve_generation(self, org, ns, generation, facts, sizes):
        self.served.append((org, ns, generation))
        self.slots[(org, ns, GEN)] = {"value": str(generation), "detail": {}}

    async def write_slot(self, spec, org, ns, slot, value, *, detail, actor, **_):
        # A generation row forgotten, or a shadow's copy row emptied.
        assert value == "" and (slot == GEN or (slot == COPY and detail == "{}"))
        kept = json.loads(detail)
        self.cleared.append((org, ns, kept))
        self.slots[(org, ns, slot)] = {"value": "", "detail": kept}

    async def delete_generations_below(self, org, ns, cls, scope, *, generation):
        self.deleted_below.append((org, ns, generation))

    # reads
    async def read_pass(self, after):
        return vector_ivf_build.Pass(
            model=MODEL,
            dim=4,
            slots=dict(self.slots),
            bands=set(),
            flights=await after.flights(),
            started=after.started,
        )

    async def read_slots(self, spec, slots, *, org=None, namespace=None, ch=None):
        return [
            {"org": o, "namespace": ns, "slot": slot, **row}
            for (o, ns, slot), row in self.slots.items()
            if slot in slots and org in (None, o) and namespace in (None, ns)
        ]

    async def models_holding(self, spec, slot, value, *, ch=None):
        return [
            (o, ns, str(row["detail"].get("model") or ""))
            for (o, ns, s), row in self.slots.items()
            if s == slot and row["value"] == value
        ]

    async def org_build_states(self, spec, org, *, ch=None):
        return [
            vi.index_state({"org": o, "namespace": ns, "method": method})
            for (o, ns), method in self.configured.items()
            if o == org
        ]

    async def method_for(self, org, ns, cls, scope="", *, spec):
        configured = self.configured.get((org, ns), vi.HNSW)
        return methods.MethodState(
            cls,
            scope,
            configured,
            configured,
            "ready",
            "override" if (org, ns) in self.configured else "default",
            None,  # type: ignore[arg-type]
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    names = ("copy_namespaces", "read_shares", "chunk_rows", "copy_rows", "missing_since")
    for name in (*names, "cluster_sizes"):
        monkeypatch.setattr(copy_repo, name, getattr(w, name))
    for name in ("begin", "advance", "copy_state", "walk", "rewrite_ready"):
        monkeypatch.setattr(vector_copy_fill, name, getattr(w, name))
    for name in (
        "next_generation",
        "of_members",
        "train_sample",
        "write_trained",
        "band_of",
        "check_recall",
        "serve_generation",
        "read_pass",
    ):
        monkeypatch.setattr(vector_ivf_build, name, getattr(w, name))
    monkeypatch.setattr(vector_centroids, "read_generation", w.read_generation)
    monkeypatch.setattr(vector_centroids, "latest_generation", w.latest_generation)
    monkeypatch.setattr(vector_centroids, "delete_generations_below", w.delete_generations_below)
    monkeypatch.setattr(vector_centroids, "has_generation", w.has_generation)
    monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", w.clusters_lease)
    monkeypatch.setattr(methods, "method_for", w.method_for)
    for name in ("read_slots", "models_holding", "org_build_states", "write_slot"):
        monkeypatch.setattr(index_state, name, getattr(w, name))
    # The back-fill's own clock, which a training that ran late moves past its limit.
    clock = types.SimpleNamespace(
        monotonic=lambda: time.monotonic() + w.clock_skip, time=lambda: time.time() + w.clock_skip
    )
    monkeypatch.setattr(backfill, "time", clock)

    async def fleet_at_cached(migration: int) -> bool:
        assert migration == vector_copy.COPY_BACKFILL_MIGRATION
        return w.gate

    monkeypatch.setattr(backfill.machines, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(budget, "switched_off", lambda: w.off)
    monkeypatch.setattr(backfill, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(settings, "vector_method_threshold_documents", THRESHOLD)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 8)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 8)
    backfill.reset()
    budget.reset_levels()
    return w


async def _pass(states: list[vi.IndexState] | None = None) -> dict[str, int]:
    """One back-fill pass after the index builds' turns over `states`, with the builds
    in flight the worker's pass counts (`build.pass_flights`), the copies under way
    among them; its seconds and a count of no rows left out."""
    held = list(states or [])
    read: list[budget.Flights] = []

    async def flights() -> budget.Flights:
        if not read:
            read.append(await build.pass_flights(vector_index_build.DOCUMENTS, held, {}, []))
        return read[0]

    outcome = await backfill.run_once(build.AfterPass(held, time.monotonic(), [], flights))
    assert outcome.pop("copy.seconds", 0) >= 0
    return {k: v for k, v in outcome.items() if k != "copy.rows" or v}


async def test_nothing_begins_before_every_replica_of_the_fleet_runs_the_gate(
    world: _World,
) -> None:
    """While the upgrade rolls nothing begins: the order, read once a day, and the
    copies' rows count its namespaces for the gauge, waiting unless their copy says
    otherwise."""
    world.rows = {("acme", "docs"): 10, ("acme", "wiki"): 20, ("acme", "kb"): 5}
    world.slots[("acme", "kb", COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}
    world.gate = False
    assert await _pass() == {}
    assert world.begun == [] and world.walked == [] and world.counted == []
    assert budget.copy_counts() == {"waiting": 2, "queued": 0, "backfilling": 0, "ready": 1}
    world.rows = {}  # not read again within the day
    assert await _pass() == {}
    assert budget.copy_counts()["waiting"] == 2


async def test_the_gate_opens_in_a_process_that_keeps_no_replica_list(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workers child reads no heartbeat into the replica list, so its list is empty:
    once the fleet runs the gate migration its pass counts the namespace queued, not
    waiting, begins its copy and holds its slot."""
    monkeypatch.setattr(instances, "_live", None)
    assert not instances.every_live_replica_at(vector_copy.COPY_MIGRATION)
    world.rows = {("acme", "docs"): 10}

    assert await _pass() == {"copy.backfilling": 1}
    assert world.begun == [("acme", "docs", "walk", "")]
    assert budget.copy_counts() == {"waiting": 0, "queued": 1, "backfilling": 0, "ready": 0}
    assert await backfill.held_flights({}) == ["acme"]


def test_the_fleet_gate_is_the_backfills_own_migration() -> None:
    """A marker past the centroids' migration: a build that runs the copy's and the
    centroids' migrations but has no erasure step for the back-fill keeps it shut."""
    root = Path(__file__).resolve().parents[2]
    number = vector_copy.COPY_BACKFILL_MIGRATION
    [gate] = (root / "schemas/migrations").glob(f"{number}_*.sql")
    assert gate.name == f"{number}_copy_backfill_gate.sql"
    assert number > ivf.CENTROIDS_MIGRATION > vector_copy.COPY_MIGRATION
    assert "COPY_BACKFILL_MIGRATION" in gate.read_text(encoding="utf-8")


def test_the_order_is_read_share_then_rows_then_name() -> None:
    rows = {("a", "x"): 5, ("a", "y"): 50, ("b", "z"): 50, ("a", "w"): 1}
    reads = {("a", "w"): 3, ("a", "x"): 3}
    assert [(r.org, r.namespace) for r in backfill.rank(rows, reads)] == [
        ("a", "x"),
        ("a", "w"),
        ("a", "y"),
        ("b", "z"),
    ]


async def test_the_order_is_read_once_a_day(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = world.copy_namespaces

    async def counted(**kw: Any) -> Any:
        calls.append("read")
        return await real(**kw)

    monkeypatch.setattr(copy_repo, "copy_namespaces", counted)
    world.rows = {("acme", "docs"): 10}
    await backfill.order(MODEL)
    await backfill.order(MODEL)
    assert calls == ["read"]
    await backfill.order("m2")
    assert calls == ["read", "read"]


async def test_namespaces_begin_in_order_past_the_builds_in_flight_and_each_orgs_share(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The slots go in order: a namespace whose org's share is taken waits, and a later
    one of another org takes the slot. A walk under way keeps its slot."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 3)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "big"): 90, ("a", "small"): 10, ("b", "one"): 20, ("c", "two"): 30}
    world.reads = {("a", "small"): 7}
    world.slots[("c", "two", COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": MODEL, "phase": "walk"},
    }

    outcome = await _pass()

    assert [(org, ns) for org, ns, *_ in world.begun] == [("a", "small"), ("b", "one")]
    assert Counter((org, ns) for org, ns, _ in world.walked) == Counter(
        {("c", "two"): 1, ("a", "small"): 1, ("b", "one"): 1}
    )
    assert outcome == {"copy.queued": 1, "copy.backfilling": 3}
    assert budget.copy_counts() == {"waiting": 0, "queued": 3, "backfilling": 1, "ready": 0}


async def test_an_order_that_cannot_be_read_is_kept_and_read_again_later(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed read of the namespaces fails no pass: the last order read is kept, none
    before the first, until `ORDER_RETRY_SECONDS` have passed, not read again each pass.
    A failed read of the searches orders the namespaces by rows alone."""
    failed: list[str] = []

    async def unread(**kw: Any) -> Any:
        failed.append("read")
        raise RuntimeError("read timed out")

    monkeypatch.setattr(copy_repo, "copy_namespaces", unread)
    world.rows = {("a", "big"): 20, ("a", "small"): 10}
    world.reads = {("a", "small"): 5}
    assert await _pass() == {}
    assert await _pass() == {}
    assert world.begun == [] and failed == ["read"]

    world.clock_skip = backfill.ORDER_RETRY_SECONDS + 1
    monkeypatch.setattr(copy_repo, "copy_namespaces", world.copy_namespaces)
    monkeypatch.setattr(copy_repo, "read_shares", unread)
    assert [r.namespace for r in await backfill.order(MODEL)] == ["big", "small"]

    world.clock_skip += backfill.ORDER_SECONDS
    monkeypatch.setattr(copy_repo, "copy_namespaces", unread)
    assert [r.namespace for r in await backfill.order(MODEL)] == ["big", "small"]
    assert failed == ["read", "read", "read"]


async def test_an_emptied_namespace_takes_no_slot_and_leaves_the_order(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its rows are counted before it takes a slot: the next namespace of its org begins
    in the same pass, and the order kept here lists it no more."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "gone"): 90, ("a", "docs"): 10}
    world.live = {("a", "gone"): 0}

    assert await _pass() == {"copy.empty": 1, "copy.backfilling": 1}
    assert world.begun == [("a", "docs", "walk", "")]
    assert ("a", "gone", COPY) not in world.slots

    world.counted.clear()
    assert await _pass() == {"copy.backfilling": 1}
    assert world.counted == []


async def test_a_walk_of_another_model_holds_no_slot(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `backfilling` row of a model no longer served is no walk under way: its org's
    slot goes to a namespace of the serving model, and a namespace that holds no row of
    that model is not walked."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "docs"): 10}
    world.slots[("a", "old", COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": "m0", "phase": "walk"},
    }

    assert await _pass() == {"copy.backfilling": 1}
    assert world.begun == [("a", "docs", "walk", "")]
    assert [ns for _org, ns, _g in world.walked] == ["docs"]


async def test_a_shadows_walk_another_build_began_holds_no_slot_and_is_emptied(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that does not know derived shadows may begin a walk on one while it serves
    beside this one. No pass goes on with it or counts it as a build in flight, so its org's
    slot goes to the next namespace in order, and the shadow's copy row is emptied once."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    shadow = "docs~derived"
    world.rows = {("a", "docs"): 10}
    world.slots[("a", shadow, COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": MODEL, "phase": "walk", "total": 4},
    }
    assert await backfill.held_flights({}) == []

    assert await _pass() == {"copy.backfilling": 1}
    assert world.begun == [("a", "docs", "walk", "")]
    assert [ns for _org, ns, _g in world.walked] == ["docs"]
    assert world.slot("a", shadow) == ("", {}) and world.cleared == [("a", shadow, {})]

    await _pass()
    assert world.cleared == [("a", shadow, {})]


async def test_a_shadows_copy_row_that_failed_to_empty_is_emptied_on_the_next_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed empty of a shadow's copy row costs no other namespace its walk, and the
    next pass empties the row."""
    shadow = "docs~derived"
    world.rows = {("a", "docs"): 10}
    world.slots[("a", shadow, COPY)] = {"value": vi.BACKFILLING, "detail": {"model": MODEL}}
    failures = [OSError("state table unavailable")]

    async def write_slot(*args: Any, **kwargs: Any) -> None:
        if failures:
            raise failures.pop()
        await _World.write_slot(world, *args, **kwargs)

    monkeypatch.setattr(index_state, "write_slot", write_slot)
    assert await _pass() == {"copy.backfilling": 1}
    assert world.cleared == [] and world.slot("a", shadow)[0] == vi.BACKFILLING
    assert [ns for _org, ns, _g in world.walked] == ["docs"]

    await _pass()
    assert world.slot("a", shadow) == ("", {}) and world.cleared == [("a", shadow, {})]


async def test_walks_under_way_past_the_builds_in_flight_wait_their_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With more walks under way than slots, after the bound is lowered, the first in
    order go on, the rest stay `backfilling` without a walk, and nothing new begins."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    world.rows = {("a", "docs"): 30, ("b", "wiki"): 20, ("c", "new"): 10}
    for org, ns in (("a", "docs"), ("b", "wiki")):
        world.slots[(org, ns, COPY)] = {
            "value": vi.BACKFILLING,
            "detail": {"model": MODEL, "phase": "walk"},
        }

    outcome = await _pass()

    assert outcome == {"copy.walk_waiting": 1, "copy.queued": 1, "copy.backfilling": 1}
    assert [(org, ns) for org, ns, _g in world.walked] == [("a", "docs")]
    assert world.begun == [] and world.slot("b", "wiki")[0] == vi.BACKFILLING


async def test_a_repair_that_begins_a_walk_takes_its_orgs_slot(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The repair walks in the same pass, and the second ready copy of the org that
    misses rows waits for the slot that walk now holds, as does a queued namespace."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "docs"): 20, ("a", "wiki"): 10, ("a", "new"): 30}
    for ns in ("docs", "wiki"):
        world.slots[("a", ns, COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}
    world.missing = True

    assert await _pass() == {
        "copy.copy_rows_missing": 1,
        "copy.check_waiting": 1,
        "copy.queued": 1,
        "copy.backfilling": 1,
    }
    assert world.begun == [("a", "docs", "walk", backfill.COPY_ROWS_MISSING)]
    assert [(org, ns) for org, ns, _g in world.walked] == [("a", "docs")]
    assert world.slot("a", "wiki")[0] == vi.READY


async def test_ready_copies_are_checked_before_the_walks_spend_the_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk goes on until the pass's budget is spent: a ready copy due its repair
    check, and a trained one due its recall check, are checked first."""
    world.rows = {("a", "big"): 10, ("a", "docs"): 10, ("a", "large"): THRESHOLD}
    world.slots[("a", "big", COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": MODEL, "phase": "walk"},
    }
    world.slots[("a", "docs", COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    walk = world.walk

    async def spends_the_pass(*args: Any, **kw: Any) -> str:
        monkeypatch.setattr(build, "PASS_BUDGET_SECONDS", -1.0)
        return await walk(*args, **kw)

    monkeypatch.setattr(vector_copy_fill, "walk", spends_the_pass)

    assert await _pass() == {"copy.backfilling": 1, "copy.ready": 2}
    assert len(world.since) == 1 and len(world.checks) == 1
    assert world.served == [("a", "large", 6)]


async def test_one_namespace_trains_at_a_time(world: _World) -> None:
    """Each training holds its sample in memory and takes a band: the walks of a pass
    run at once, their trainings one after another."""
    world.rows = {("a", "large"): THRESHOLD, ("b", "large"): THRESHOLD}
    world.configured[("a", "large")] = world.configured[("b", "large")] = vi.HNSW

    await _pass()

    assert sorted(world.trained) == [("a", "large"), ("b", "large")]
    assert world.most_training == 1


async def test_only_an_hnsw_namespace_past_the_threshold_with_no_generation_trains_first(
    world: _World,
) -> None:
    """It trains on its chunks before its first batch, its start stamped on the copy's
    row where an erasure waits it out, and walks by that generation; a namespace below
    the threshold, of another method, with no `method` row (it takes no build) or already
    clustered walks as one cluster."""
    world.rows = {
        ("a", "large"): THRESHOLD,
        ("a", "small"): THRESHOLD - 1,
        ("a", "scan"): THRESHOLD * 2,
        ("a", "plain"): THRESHOLD * 4,
        ("a", "clustered"): THRESHOLD * 3,
    }
    for ns in ("large", "small", "clustered"):
        world.configured[("a", ns)] = vi.HNSW
    world.configured[("a", "scan")] = "codes_first"
    world.slots[("a", "clustered", GEN)] = {"value": "3", "detail": {}}

    await _pass()

    phases = {ns: phase for _org, ns, phase, _reason in world.begun}
    assert phases == {
        "large": vi.PHASE_TRAIN,
        "small": "walk",
        "scan": "walk",
        "plain": "walk",
        "clustered": "walk",
    }
    assert world.trained == [("a", "large")]
    # the training's start, then a batch's start of each walk
    assert {stamp for _org, _ns, stamp in world.stamped} == {(vi.FILL_STARTED_AT,)}
    assert Counter(ns for _org, ns, _stamp in world.stamped) == Counter(
        {"large": 2, "small": 1, "scan": 1, "plain": 1, "clustered": 1}
    )
    assert dict(((ns, g) for _org, ns, g in world.walked)) == {
        "large": 5,
        "small": 0,
        "scan": 0,
        "plain": 0,
        "clustered": 0,
    }
    assert world.slot("a", "large")[1]["generation"] == 5
    assert world.slot("a", "large")[1]["band"] == 16


async def test_a_sample_read_too_late_leaves_the_copy_one_cluster(world: _World) -> None:
    """A sample read past the time a batch's insert begins by trains nothing, so the
    write of a training ends inside the erasure's wait."""
    world.rows = {("a", "large"): THRESHOLD}
    world.configured[("a", "large")] = vi.HNSW
    world.late = True

    await _pass()

    assert world.trained == [("a", "large")]
    assert world.walked == [("a", "large", 0)]
    _value, detail = world.slot("a", "large")
    assert "generation" not in detail and detail["phase"] == "walk"


async def test_centroids_named_past_the_erasures_wait_are_deleted_again(
    world: _World,
) -> None:
    """An erasure that waited out the training's start and read the copy's row before
    it named the generation passed the namespace by, so the generation is deleted and
    the copy is walked as one cluster."""
    world.rows = {("a", "large"): THRESHOLD}
    world.configured[("a", "large")] = vi.HNSW
    world.slow_write = True

    await _pass()

    assert world.deleted_below == [("a", "large", 6)]
    assert world.walked == [("a", "large", 0)]
    _value, detail = world.slot("a", "large")
    assert "generation" not in detail and "band" not in detail and detail["phase"] == "walk"


@pytest.mark.parametrize("change", ["builds_off", "method"])
async def test_a_walk_begun_to_train_that_no_longer_qualifies_walks_as_one_cluster(
    world: _World, change: str
) -> None:
    """Its training was put off when it began, and before its turn the builds went off
    or its method stopped being `hnsw`: it trains nothing and walks as one cluster."""
    world.rows = {("a", "large"): THRESHOLD}
    world.configured[("a", "large")] = vi.HNSW
    world.slots[("a", "large", COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": MODEL, "phase": vi.PHASE_TRAIN, "total": THRESHOLD},
    }
    if change == "builds_off":
        world.off = True
    else:
        world.configured[("a", "large")] = "codes_first"

    assert await _pass() == {"copy.backfilling": 1}

    assert world.trained == [] and world.walked == [("a", "large", 0)]
    _value, detail = world.slot("a", "large")
    assert detail["phase"] == "walk" and "generation" not in detail


async def test_with_the_builds_off_copies_still_fill_and_none_trains(world: _World) -> None:
    """Under budget 0 an `ivf` namespace is filled here too, as one cluster."""
    world.off = True
    world.rows = {("a", "large"): THRESHOLD * 5, ("a", "kb"): THRESHOLD * 5}
    ivf_state = vi.index_state({"org": "a", "namespace": "kb", "method": vi.IVF})

    await _pass([ivf_state])

    assert world.trained == []
    assert sorted((ns, g) for _org, ns, g in world.walked) == [("kb", 0), ("large", 0)]


async def test_an_ivf_namespace_is_its_builds_while_the_builds_run(world: _World) -> None:
    world.rows = {("a", "kb"): 10, ("a", "docs"): 10}
    ivf_state = vi.index_state({"org": "a", "namespace": "kb", "method": vi.IVF})
    await _pass([ivf_state])
    assert [ns for _org, ns, _g in world.walked] == ["docs"]


async def test_a_copy_of_another_model_begins_again(world: _World) -> None:
    world.rows = {("a", "docs"): 10}
    world.slots[("a", "docs", COPY)] = {"value": vi.READY, "detail": {"model": "m0"}}
    await _pass()
    assert world.begun == [("a", "docs", "walk", "")]
    assert world.slot("a", "docs")[1]["model"] == MODEL


async def test_a_trained_copy_serves_its_generation_after_its_check(world: _World) -> None:
    """Once the walk is ready, the next pass moves the trained generation to the means of
    the rows each id holds, under the clusters lease, as generation 6 the copy's row
    names, then checks its recall: passed, the `generation` row names it, under the
    lease, and older generations go; failed, it is deleted and the copy stays one
    cluster."""
    world.rows = {("a", "large"): THRESHOLD}
    world.configured[("a", "large")] = world.configured[("a", "other")] = vi.HNSW
    world.walk_leaves = vi.READY
    await _pass()
    assert world.slot("a", "large") == (
        vi.READY,
        {"model": MODEL, "copied": 0, "generation": 5, "band": 16},
    )
    assert world.members == []

    await _pass()
    assert world.members == [("a", "large")] and world.leased == [("a", "large")] * 2
    assert world.slot("a", "large")[1]["generation"] == 6
    assert world.slot("a", "large")[1][vector_ivf_maintenance.OF_MEMBERS] == 6
    assert world.checks == [(None, None)]
    assert world.served == [("a", "large", 6)]
    assert world.deleted_below == [("a", "large", 6)]

    world.rows = {("a", "other"): THRESHOLD}
    backfill.reset()  # the next day's order
    world.verdict = "failed"
    world.served.clear()
    world.deleted_below.clear()
    await _pass()
    await _pass()
    assert world.served == []
    assert world.deleted_below == [("a", "other", 7)]
    _value, detail = world.slot("a", "other")
    assert "generation" not in detail and detail["reason"] == vi.RECALL_CHECK_FAILED
    assert vector_ivf_maintenance.OF_MEMBERS not in detail


async def test_a_mark_of_another_generation_moves_the_one_named_to_its_members(
    world: _World,
) -> None:
    """A copy's row whose `of_members` names a generation other than its own, as a writer
    that does not know the key leaves it when it trains again, moves the generation it
    names to the means of its members before the check; one that names its own does
    not."""
    world.configured[("a", "large")] = world.configured[("a", "other")] = vi.HNSW
    ready = {"model": MODEL, "copied": 0, "band": 16}
    for ns, generation, mark in (("large", 7, 6), ("other", 9, 9)):
        detail = {**ready, "generation": generation, vector_ivf_maintenance.OF_MEMBERS: mark}
        world.slots[("a", ns, COPY)] = {"value": vi.READY, "detail": detail}

    world.rows = {("a", "large"): THRESHOLD}
    await _pass()
    assert world.members == [("a", "large")]
    assert world.slot("a", "large")[1][vector_ivf_maintenance.OF_MEMBERS] == 8
    assert world.served == [("a", "large", 8)]

    world.rows = {("a", "other"): THRESHOLD}
    backfill.reset()  # the next day's order
    await _pass()
    assert world.members == [("a", "large")]
    assert world.served == [("a", "large", 8), ("a", "other", 9)]


@pytest.mark.parametrize("case", ["passed", "failed", "late"])
async def test_the_centroid_deletes_run_inside_the_ivf_builds_journal_path(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    census_guard: Callable[[Any], None],
    case: str,
) -> None:
    """The deletes of the generations below one that passed its check, of one that failed
    it and of one named past the erasure's wait send their statement while the guard
    refuses a delete from a content table outside a journal path that holds it. Fails when
    one runs outside the `ivf` build's path: the pass notes an error and deletes nothing,
    and a server counts a governance bypass."""
    stub = world.delete_generations_below

    async def guarded(*args: Any, **kw: Any) -> None:
        # as `CHClient.execute` does
        governance_journal.observe_statement(vector_centroids.DELETE_GENERATIONS_BELOW)
        await stub(*args, **kw)

    monkeypatch.setattr(vector_centroids, "delete_generations_below", guarded)
    world.rows = {("a", "large"): THRESHOLD}
    world.configured[("a", "large")] = vi.HNSW
    world.walk_leaves = vi.READY
    world.verdict = "failed" if case == "failed" else "passed"
    world.slow_write = case == "late"

    await _pass()
    await _pass()

    # A passed check keeps the means of the trained generation's rows (6) and deletes 5;
    # a failed one deletes both; centroids written late go before any mean is taken.
    assert world.deleted_below == [("a", "large", 7 if case == "failed" else 6)]
    assert governance_journal.bypasses() == []
    # Outside the back-fill the guard refuses the same statement.
    with pytest.raises(GovernanceBypass, match="loom.vector_centroids"):
        await vector_centroids.delete_generations_below("a", "large", "documents", "", generation=1)


async def test_a_check_the_budget_ends_keeps_what_it_reached_for_the_next(
    world: _World,
) -> None:
    world.rows = {("a", "large"): THRESHOLD}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    world.verdict = "spent"
    world.reached = (128, 90)

    assert await _pass() == {"copy.ready": 1}
    assert world.served == [] and world.deleted_below == []
    value, detail = world.slot("a", "large")
    assert value == vi.READY and detail["generation"] == 6
    assert (detail["probes"], detail["codes_multiplier"]) == (128, 90)

    await _pass()
    assert world.checks == [(None, None), (128, 90)]
    # its centroids moved to the means of their members once
    assert world.members == [("a", "large")]


async def test_a_generation_an_erasure_forgot_leaves_the_copy_one_cluster(
    world: _World,
) -> None:
    """A walk or a check that finds its generation gone drops it from the copy's row:
    the walk copies on as one cluster, and nothing is checked or served."""
    world.rows = {("a", "walking"): THRESHOLD, ("a", "ready"): THRESHOLD}
    world.slots[("a", "walking", COPY)] = {
        "value": vi.BACKFILLING,
        "detail": {"model": MODEL, "phase": "walk", "generation": 5, "band": 16},
    }
    world.slots[("a", "ready", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    world.gone = {("a", "walking"), ("a", "ready")}

    assert await _pass() == {"copy.backfilling": 1, "copy.ready": 1}

    assert world.walked == [("a", "walking", 0)]
    assert world.checks == [] and world.served == []
    for ns in ("walking", "ready"):
        _value, detail = world.slot("a", ns)
        assert "generation" not in detail and "band" not in detail


async def test_a_walk_stops_before_its_next_batch_once_an_erasure_deleted_its_generation(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The erasure deletes the centroids and forgets the generation after the walk read
    them, and a batch that ran across it writes the generation back to the copy's row:
    the walk begins no batch by the deleted centroids, and the next pass drops the
    generation and walks on as one cluster."""
    world.rows = {("a", "large"): THRESHOLD}
    detail = {"model": MODEL, "phase": "walk", "generation": 5, "band": 16}
    world.slots[("a", "large", COPY)] = {"value": vi.BACKFILLING, "detail": detail}
    read = world.read_generation

    async def read_then_erase(org: str, ns: str, *args: Any, **kw: Any) -> Any:
        held = await read(org, ns, *args, **kw)
        world.gone.add((org, ns))
        await backfill.forget_clusters(org, [ns], actor="erasure")
        world.slots[(org, ns, COPY)] = {"value": vi.BACKFILLING, "detail": dict(detail)}
        return held

    monkeypatch.setattr(vector_centroids, "read_generation", read_then_erase)

    assert await _pass() == {"copy.waiting": 1}
    assert world.walked == [("a", "large", 5)] and world.stamped == []

    monkeypatch.setattr(vector_centroids, "read_generation", read)
    assert await _pass() == {"copy.backfilling": 1}
    assert world.walked[1:] == [("a", "large", 0)]
    _value, held = world.slot("a", "large")
    assert "generation" not in held and "band" not in held


async def test_a_generation_forgotten_while_its_check_ran_is_not_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure that clears the copy's row after the check read it: the `generation`
    row the check wrote is emptied again, keeping what the next training reads, and no
    older generation is deleted."""
    world.rows = {("a", "large"): THRESHOLD}
    filed = {methods.FILED_IDS: [1, 4], methods.CLUSTERS_CAPPED_BY: ""}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16, **filed},
    }
    served = world.serve_generation

    async def serve_then_forget(org, ns, generation, facts, sizes):
        await served(org, ns, generation, facts, sizes)
        world.slots[(org, ns, COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}

    monkeypatch.setattr(vector_ivf_build, "serve_generation", serve_then_forget)

    await _pass()

    assert world.served == [("a", "large", 6)]
    assert world.cleared == [("a", "large", filed)]
    assert world.slot("a", "large", GEN)[0] == ""
    assert world.deleted_below == []


async def test_a_check_waits_while_another_holder_keeps_the_clusters_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure's re-centre or a split holds the lease: the generation moves to the
    means of its members, and is named, only once the check holds it. A check whose
    serve waited keeps what it reached."""
    world.rows = {("a", "large"): THRESHOLD}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    world.lease_held = True
    assert await _pass() == {"copy.check_waiting": 1}
    assert world.members == [] and world.checks == [] and world.served == []

    world.lease_held = False
    check = world.check_recall

    async def then_held(*args: Any, **kw: Any) -> Any:
        world.lease_held = True
        return await check(*args, **kw)

    monkeypatch.setattr(vector_ivf_build, "check_recall", then_held)
    assert await _pass() == {"copy.check_waiting": 1}
    assert world.members == [("a", "large")] and world.served == []
    _value, detail = world.slot("a", "large")
    assert (detail["generation"], detail["probes"]) == (6, 64)

    world.lease_held = False
    monkeypatch.setattr(vector_ivf_build, "check_recall", check)
    assert await _pass() == {"copy.ready": 1}
    assert world.served == [("a", "large", 6)] and world.members == [("a", "large")]


async def test_a_generation_an_erasure_deleted_while_its_check_ran_is_not_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure's re-centre deletes every generation no read serves: the serve, under
    the lease, finds it gone, and the copy stays one cluster."""
    world.rows = {("a", "large"): THRESHOLD}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    check = world.check_recall

    async def then_erased(org: str, ns: str, *args: Any, **kw: Any) -> Any:
        world.gone.add((org, ns))
        return await check(org, ns, *args, **kw)

    monkeypatch.setattr(vector_ivf_build, "check_recall", then_erased)
    assert await _pass() == {"copy.ready": 1}
    assert world.served == [] and world.slot("a", "large", GEN) == ("", {})
    _value, detail = world.slot("a", "large")
    assert "generation" not in detail and vector_ivf_maintenance.OF_MEMBERS not in detail


async def test_a_copy_and_an_hnsw_build_of_one_org_share_its_slot(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph building for org `a` holds its one slot, so its copy waits while `b`'s
    begins; the copy under way then holds `b`'s slot for every build of the next pass."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "docs"): 10, ("b", "docs"): 10}
    graph = vi.index_state(
        {"org": "a", "namespace": "graph", "method": vi.HNSW, "build": vi.BUILDING}
    )
    assert budget.in_flight(graph)

    assert await _pass([graph]) == {"copy.queued": 1, "copy.backfilling": 1}
    assert [(org, ns) for org, ns, *_ in world.begun] == [("b", "docs")]

    flights = await build.pass_flights(vector_index_build.DOCUMENTS, [], {}, [])
    assert flights.wait("b") == budget.VECTOR_ORG_BUILDS_SETTING
    assert flights.wait("a") is None
    # The memory builds count it too: the bound is the deployment's.
    memory = await build.pass_flights(memory_index_build.MEMORY, [], {DOCUMENT_INDEX: []}, [])
    assert memory.wait("b") == budget.VECTOR_ORG_BUILDS_SETTING


async def test_a_check_waits_for_a_slot_of_its_org(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the recall check of a trained copy nor the repair check of a ready one
    runs while its org's builds hold every slot."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world.rows = {("a", "large"): THRESHOLD, ("a", "docs"): 10}
    world.slots[("a", "large", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "generation": 5, "band": 16},
    }
    world.slots[("a", "docs", COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}
    graph = vi.index_state(
        {"org": "a", "namespace": "graph", "method": vi.HNSW, "build": vi.BUILDING}
    )

    assert await _pass([graph]) == {"copy.check_waiting": 2}
    assert world.checks == [] and world.since == []

    assert await _pass() == {"copy.ready": 2}
    assert world.served == [("a", "large", 6)] and len(world.since) == 1


async def test_only_a_walk_under_way_holds_a_slot_and_not_one_its_ivf_build_holds(
    world: _World,
) -> None:
    world.slots[("a", "docs", COPY)] = {"value": vi.BACKFILLING, "detail": {"model": MODEL}}
    world.slots[("a", "kb", COPY)] = {"value": vi.BACKFILLING, "detail": {"model": MODEL}}
    world.slots[("a", "done", COPY)] = {"value": vi.READY, "detail": {"model": MODEL}}
    # A walk of a model no longer served: no pass goes on with it.
    world.slots[("a", "old", COPY)] = {"value": vi.BACKFILLING, "detail": {"model": "m0"}}
    states = {DOCUMENT_INDEX: [vi.index_state({"org": "a", "namespace": "kb", "method": vi.IVF})]}

    assert await backfill.held_flights(states) == ["a"]
    world.off = True  # the builds off: the back-fill fills the `ivf` namespace's copy
    assert await backfill.held_flights(states) == ["a", "a"]
    world.gate = False
    assert await backfill.held_flights(states) == []


async def test_a_namespace_with_no_live_row_writes_nothing_and_the_rows_copied_count(
    world: _World,
) -> None:
    world.rows = {("a", "gone"): 10, ("a", "docs"): 10, ("b", "wiki"): 10}
    world.live = {("a", "gone"): 0}
    world.gained = {("a", "docs"): 7, ("b", "wiki"): 5}

    outcome = await _pass()

    assert outcome == {"copy.empty": 1, "copy.backfilling": 2, "copy.rows": 12}
    assert ("a", "gone", COPY) not in world.slots
    assert sorted(ns for _org, ns, _g in world.walked) == ["docs", "wiki"]


async def test_an_erasure_forgets_the_generation_each_copys_row_names(world: _World) -> None:
    """Of the namespaces the erasure reaches, each copy's row that names a generation
    loses it with the rest of what its clusters were: a ready one by a rewrite of its
    `ready` row, a walk by the walk's own write. The `generation` rows are the erasure's
    to empty, and the rows of every other namespace stay as they are."""

    def copy(value: str, **detail: Any) -> dict[str, Any]:
        return {"value": value, "detail": {"model": MODEL, **detail}}

    world.slots.update(
        {
            ("a", "trained", COPY): copy(vi.READY, generation=5, band=16, probes=80),
            ("a", "trained", GEN): {"value": "5", "detail": {}},
            ("a", "walking", COPY): copy(vi.BACKFILLING, phase="walk", generation=6, band=8),
            ("a", "plain", COPY): copy(vi.READY),
            ("a", "other", COPY): copy(vi.READY, generation=7),
            ("b", "trained", COPY): copy(vi.READY, generation=2),
        }
    )

    await backfill.forget_clusters("a", {"trained", "walking", "plain"}, actor="erasure")

    assert world.slot("a", "trained") == (vi.READY, {"model": MODEL})
    assert world.slot("a", "walking") == (vi.BACKFILLING, {"model": MODEL, "phase": "walk"})
    assert [ns for _org, ns, _detail, _stamp in world.rewritten] == ["trained"]
    assert world.slot("a", "plain") == (vi.READY, {"model": MODEL})
    assert world.slot("a", "trained", GEN)[0] == "5" and world.cleared == []
    assert world.slot("a", "other")[1]["generation"] == 7
    assert world.slot("b", "trained")[1]["generation"] == 2


async def test_an_erasure_finds_the_clusters_the_backfill_trained_and_no_read_serves(
    world: _World,
) -> None:
    """Of the namespaces it reaches and of every trained walk under way in the org, each
    that is not `ivf`, whose copy's row names a generation and whose `generation` row
    names none is found, and found again until its copy's row forgets the generation. A
    generation that serves is the erasure's re-centre's, and the rest stay as they are."""

    def copy(value: str, **detail: Any) -> dict[str, Any]:
        return {"value": value, "detail": {"model": MODEL, **detail}}

    world.configured[("a", "kb")] = vi.IVF
    world.slots.update(
        {
            ("a", "trained", COPY): copy(vi.READY, generation=5, band=16, probes=80),
            ("a", "trained", GEN): {"value": "5", "detail": {}},
            ("a", "checking", COPY): copy(vi.READY, generation=8, band=24),
            ("a", "walking", COPY): copy(vi.BACKFILLING, phase="walk", generation=6, band=8),
            ("a", "plain", COPY): copy(vi.READY),
            ("a", "kb", COPY): copy(vi.READY, generation=3),
            ("a", "kb", GEN): {"value": "3", "detail": {}},
            ("a", "named", COPY): copy(vi.READY),
            ("a", "named", GEN): {"value": "4", "detail": {}},
            ("a", "other", COPY): copy(vi.READY, generation=7),
            ("b", "walking", COPY): copy(vi.BACKFILLING, phase="walk", generation=2),
        }
    )
    reached = ["trained", "checking", "plain", "kb", "named"]

    async def found() -> list[str]:
        return backfill.trained_namespaces(await backfill.cluster_state("a"), reached)

    trained = await found()
    assert trained == ["checking", "walking"]
    assert await found() == trained
    assert world.rewritten == [] and world.cleared == []

    await backfill.forget_clusters("a", trained, actor="erasure")

    assert await found() == []
    assert world.slot("a", "checking") == (vi.READY, {"model": MODEL})
    assert world.slot("a", "walking") == (vi.BACKFILLING, {"model": MODEL, "phase": "walk"})
    assert world.slot("a", "trained")[1]["generation"] == 5
    assert world.slot("a", "trained", GEN)[0] == "5"
    assert world.slot("a", "kb") == (vi.READY, {"model": MODEL, "generation": 3})
    assert world.slot("a", "kb", GEN)[0] == "3"
    assert world.slot("a", "named", GEN)[0] == "4"
    assert world.slot("a", "other")[1]["generation"] == 7
    assert world.slot("b", "walking")[1]["generation"] == 2


async def test_a_ready_copy_missing_rows_backfills_again_and_a_clean_one_moves_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean look stamps its time and counts the namespace's live rows again, which
    have grown since the copy became ready: a search bounds the copies it reads whole by
    that count, and the status shows the copy holding all of them. A look that finds a
    chunk row with no copy row begins the walk again."""
    world.rows = {("a", "docs"): 10}
    world.live[("a", "docs")] = 12
    ready_at = "2026-12-01 10:00:00.000"
    world.slots[("a", "docs", COPY)] = {
        "value": vi.READY,
        "detail": {"model": MODEL, "copied": 10, "total": 10, "ready_at": ready_at},
    }
    monkeypatch.setattr(vector_copy_fill, "settle_ms", lambda: 60_000)

    assert await _pass() == {"copy.ready": 1}
    # the first look reads from the copy's ready time, less the settle margin
    assert world.since == [datetime(2026, 12, 1, 9, 59)]
    [(_org, _ns, detail, stamp)] = world.rewritten
    assert stamp == (backfill.CHECKED_TO,)
    assert detail == {"model": MODEL, "copied": 12, "total": 12, "ready_at": ready_at}

    # hourly: not again within the hour of the clean look
    world.clock_skip = vi.AUDIT_SECONDS - 60
    assert await _pass() == {"copy.ready": 1}
    assert len(world.since) == 1

    world.clock_skip = vi.AUDIT_SECONDS + 1
    world.missing = True
    assert await _pass() == {"copy.copy_rows_missing": 1, "copy.backfilling": 1}
    assert len(world.since) == 2
    assert world.begun == [("a", "docs", "walk", backfill.COPY_ROWS_MISSING)]
    assert world.slot("a", "docs")[0] == vi.BACKFILLING


def test_the_doctor_line_counts_by_the_copys_row() -> None:
    names = [("a", "x"), ("a", "y"), ("a", "z")]
    slots = {
        ("a", "x"): (vi.READY, {"model": MODEL}),
        ("a", "y"): (vi.READY, {"model": MODEL}),
        ("a", "z"): (vi.BACKFILLING, {"model": MODEL}),
    }
    counts = backfill.count_states(names, slots, model=MODEL, gate=True)
    assert backfill.summary(counts) == (False, "2 of 3 namespaces ready (backfilling 1)")
    slots[("a", "z")] = (vi.READY, {"model": MODEL})
    counts = backfill.count_states(names, slots, model=MODEL, gate=True)
    assert backfill.summary(counts) == (True, "3 of 3 namespaces ready")
    slots[("a", "z")] = (vi.READY, {"model": "m0"})
    assert backfill.count_states(names, slots, model=MODEL, gate=False)["waiting"] == 1

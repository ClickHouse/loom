"""The phases of the memory `ivf` build (`server/memory/app/vector_ivf_build.py`) over a
coded copy held in memory: a training numbered above every cluster id the copy holds,
the rewrite of the fresh tier and an earlier generation's ids into the trained
clusters, the recall check that serves the generation or fails the build and goes on
across passes, the prune of the generations below the serving one, a purge that begins
the build again, the upkeep that moves a ready copy's fresh tier, and the sweep of the
namespaces that left `ivf`.

A defect these fail on: a generation whose ids overlap a cluster the copy holds; a row
left outside the generation's clusters, or held twice after a turn stopped between a
batch's insert and its delete; a generation served below the recall floor, or whose
`generation` row does not record the probes and multiplier its check settled on; a
failed check that does not raise the multiplier before the probes, or widens the probes
past the clamp; a check the pass's budget cut that reads a sampled vector's exact
neighbours again in the next pass, or keeps them in the build row once it served; old
generations kept while the fresh tier's moves keep rewriting the build row; a purge
that leaves a generation serving or its centroids stored; a ready copy's fresh tier
left out of its clusters; and a sweep that stops at the first namespace whose delete
fails, runs past the pass's budget, reads the copy with no budget left, begins again
from the first namespace after the budget cut it, or costs the pass its turns.
"""

from __future__ import annotations

import json
import random
import time
from collections import Counter
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import instances, org_registry
from server.core.vectors.index import budget, build, methods, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.memory.app import vector_ivf_build as ivf_build
from server.memory.store import vector_copy as store
from server.settings import settings

ORG, NS, MODEL, DIM = "acme", "team", "m", 4
# Three far-apart groups of memory keys, a value row and a key row each: a training of
# three clusters finds each group's.
GROUPS, KEYS = 3, 20
ROWS = GROUPS * KEYS * 2
# A cluster's rows, and the scan threshold, which two clusters' rows stay below.
CLUSTER_ROWS, SCAN_ROWS = 40, 100
# An earlier generation's cluster, which holds the first group's rows.
OLD_CID = 5


def _row(group: int, i: int, leg: str, cid: int) -> dict[str, Any]:
    """A copy row of the `private` scope, near the unit vector of its group's axis."""
    rng = random.Random(f"{group}-{i}-{leg}")
    vector = [rng.uniform(-0.05, 0.05) for _ in range(DIM)]
    vector[group] += 1.0
    return {
        "scope": "private",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "memory_key": f"g{group}-k{i:02d}",
        "version": 1,
        "leg": leg,
        "cid": cid,
        "embedding": vector,
    }


def _key(row: dict[str, Any]) -> tuple[Any, ...]:
    return store.FACTS.key_of(row)


def _memory_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["agent"], row["user_id"], row["session_id"], row["memory_key"])


def _nearest(
    rows: list[dict[str, Any]], vector: Any, count: int
) -> list[tuple[tuple[str, str, str, str], float, int]]:
    """The memory keys of `rows` nearest `vector` by cosine distance, each once with the
    nearer of its rows' distances and its rows, nearest first, at most `count`."""
    q = np.asarray(vector, dtype=np.float64)
    best: dict[tuple[str, str, str, str], float] = {}
    held: Counter[tuple[str, str, str, str]] = Counter()
    for r in rows:
        v = np.asarray(r["embedding"], dtype=np.float64)
        distance = 1.0 - float(q @ v / (np.linalg.norm(q) * np.linalg.norm(v)))
        key = _memory_key(r)
        best[key] = min(distance, best.get(key, distance))
        held[key] += 1
    ranked = sorted(best.items(), key=lambda kv: (kv[1], kv[0]))[:count]
    return [(key, distance, held[key]) for key, distance in ranked]


class _World:
    """A namespace's memory copy, its state rows and its centroids, as the build's
    statements read and write them."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.builds: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
        self.generation: tuple[str, dict[str, Any]] = ("", {})
        self.generations: dict[int, vector_centroids.Generation] = {}
        self.failed: list[tuple[str, str]] = []
        # The probes and multiplier of each clustered read, and whether it finds nothing.
        self.reads: list[tuple[int, int]] = []
        self.miss = False

    def in_range(self, ids: tuple[int, int]) -> list[dict[str, Any]]:
        return [r for r in self.rows if ids[0] <= r["cid"] <= ids[1]]

    def state(self, build: str, **detail: Any) -> vi.IndexState:
        """The namespace's build row as a pass reads it, its method row an hour old."""
        built = {"method": vi.IVF, "reset": 0, "model": MODEL, "width": DIM, **detail}
        return vi.index_state(
            {
                "org": ORG,
                "namespace": NS,
                "method": vi.IVF,
                "method_age_ms": 3600 * 1000,
                "build": build,
                "build_age_ms": 1000,
                f"{vi.STARTED_AT}_age_ms": 60_000,
                f"{vi.AUDITED_AT}_age_ms": 1000,
                "build_detail": json.dumps(built),
            }
        )

    def serve(self, generation: int, ids: tuple[int, int]) -> None:
        """A served generation whose clusters `ids` hold the copy's clustered rows."""
        matrix = np.eye(ids[1] - ids[0] + 1, DIM, dtype=np.float32)
        cids = np.arange(ids[0], ids[1] + 1, dtype=np.uint32)
        sizes = {int(c): sum(r["cid"] == c for r in self.rows) for c in cids}
        self.generations[generation] = vector_centroids.Generation(cids, matrix, sizes)
        detail = {methods.FILED_IDS: list(ids), "probes": 1, "codes_multiplier": 25}
        self.generation = (methods.generation_value(generation, "t"), detail)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    rows = [
        _row(g, i, leg, OLD_CID if g == 0 else 0)
        for g in range(GROUPS)
        for i in range(KEYS)
        for leg in ("value", "key")
    ]
    w = _World(rows)

    async def write_build(spec: Any, org: str, ns: str, value: str, **kw: Any) -> None:
        w.builds.append((value, json.loads(kw["detail"]), tuple(kw["stamp"])))

    async def copy_state(spec: Any, org: str, ns: str) -> vi.IndexState:
        value = w.builds[-1][0] if w.builds else ""
        return vi.index_state({"org": org, "namespace": ns, "method": vi.IVF, "build": value})

    async def read_slots(spec: Any, slots: Any, **kw: Any) -> list[dict[str, Any]]:
        return [{"value": w.generation[0], "detail": w.generation[1]}]

    async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **kw: Any) -> None:
        assert slot == ivf_build.FACTS.generation_slot
        w.generation = (value, json.loads(kw["detail"]))

    async def latest_generation(*args: Any) -> int:
        return max(w.generations, default=0)

    async def write_generation(*args: Any, generation: int, **kw: Any) -> None:
        ids = np.asarray(kw["ids"], dtype=np.uint32)
        rows = {int(c): int(n) for c, n in zip(ids, kw["rows"], strict=True)}
        w.generations[generation] = vector_centroids.Generation(ids, kw["matrix"], rows)

    async def read_generation(*args: Any, generation: int, **kw: Any) -> Any:
        return w.generations.get(generation)

    async def delete_other_generations(*args: Any, generation: int) -> None:
        w.generations = {g: c for g, c in w.generations.items() if g == generation}

    async def cluster_sizes(*args: Any, **kw: Any) -> dict[int, int]:
        return dict(Counter(r["cid"] for r in w.rows))

    async def sample_vectors(*args: Any, rows: int, **kw: Any) -> np.ndarray:
        return np.asarray([r["embedding"] for r in w.rows[:rows]], dtype=np.float16)

    async def rewrite_rows(*args: Any, ids: tuple[int, int], rows: int, **kw: Any) -> list[Any]:
        outside = [dict(r) for r in w.rows if not ids[0] <= r["cid"] <= ids[1]]
        return sorted(outside, key=lambda r: (r["cid"], _key(r)))[:rows]

    async def held_in_range(*args: Any, ids: tuple[int, int], keys: Any, **kw: Any) -> set[Any]:
        return {_key(r) for r in w.in_range(ids)} & set(keys)

    async def insert_moved(copy: Any, rows: list[dict[str, Any]], **kw: Any) -> None:
        w.rows += rows

    async def delete_moved(*args: Any, moved: Any, **kw: Any) -> None:
        gone = set(moved)
        w.rows = [r for r in w.rows if (r["cid"], _key(r)) not in gone]

    async def recall_sample(*args: Any, leg: str, vectors: int, **kw: Any) -> list[Any]:
        return [(_key(r), r["embedding"]) for r in w.rows if r["leg"] == leg][:vectors]

    async def exact_neighbours(*args: Any, of: Any, vector: Any, count: int, **kw: Any) -> Any:
        others = [r for r in w.rows if r["scope"] == of[0] and _memory_key(r) != tuple(of[1:5])]
        return [key for key, _distance, _n in _nearest(others, vector, count)]

    async def candidates(*args: Any, vector: Any, cids: Any, count: int, **kw: Any) -> Any:
        w.reads.append((len(cids) - 1, int(kw["multiplier"])))  # the fresh tier and the probes
        if w.miss:
            return []
        probed = [r for r in w.rows if r["scope"] == kw["scope"] and r["cid"] in set(cids)]
        return [
            dict(zip(("agent", "user_id", "session_id", "memory_key"), key, strict=True))
            | {"distance": distance, "n": n}
            for key, distance, n in _nearest(probed, vector, count)
        ]

    for name, fake in (
        ("write_build", write_build),
        ("copy_state", copy_state),
        ("read_slots", read_slots),
        ("write_slot", write_slot),
    ):
        monkeypatch.setattr(index_state, name, fake)
    for name, fake in (
        ("latest_generation", latest_generation),
        ("write_generation", write_generation),
        ("read_generation", read_generation),
        ("delete_other_generations", delete_other_generations),
    ):
        monkeypatch.setattr(vector_centroids, name, fake)
    for name, fake in (
        ("cluster_sizes", cluster_sizes),
        ("sample_vectors", sample_vectors),
        ("rewrite_rows", rewrite_rows),
        ("held_in_range", held_in_range),
        ("insert_moved", insert_moved),
        ("delete_moved", delete_moved),
        ("recall_sample", recall_sample),
        ("exact_neighbours", exact_neighbours),
        ("candidates", candidates),
    ):
        monkeypatch.setattr(store, name, fake)
    monkeypatch.setattr(
        build, "record_failed", lambda table, reason: w.failed.append((table, reason))
    )
    monkeypatch.setattr(ivf_build.thresholds, "scan_rows", lambda cls: SCAN_ROWS)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", CLUSTER_ROWS)
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 25)
    return w


def _env() -> ivf_build.Pass:
    return ivf_build.Pass(ivf_build.FACTS, model=MODEL, dim=DIM, flights=budget.Flights())


class _Embedder:
    model_name, dim = MODEL, DIM


async def test_a_trained_generation_takes_every_row_and_serves_once_its_recall_passes(
    world: _World,
) -> None:
    trained = world.state(vi.CLUSTERING, phase=vi.PHASE_TRAIN, rows=ROWS)

    assert await ivf_build.turn(trained, _env()) == vi.READY
    (g,) = world.generations
    ids = world.generations[g].ids
    # Numbered above every cluster id the copy held: the fresh tier and the old cluster.
    assert (g, int(ids[0]), len(ids)) == (1, OLD_CID + 1, GROUPS)
    lo, hi = int(ids[0]), int(ids[-1])
    assert len(world.in_range((lo, hi))) == len(world.rows) == ROWS
    assert len({_key(r) for r in world.rows}) == ROWS
    # Each group's rows share a cluster.
    for group in range(GROUPS):
        assert len({r["cid"] for r in world.rows if r["memory_key"][1] == str(group)}) == 1
    value, served = world.generation
    assert methods.generation_of(value) == g
    assert served["recall"] == {"value": 1.0, "key": 1.0}
    assert (served["probes"], served["codes_multiplier"], served[ivf_build.FRESH_ROWS]) == (
        1,
        25,
        0,
    )
    assert served[methods.FILED_IDS] == [lo, hi]
    phases = dict.fromkeys(d["phase"] for _value, d, _stamp in world.builds if "phase" in d)
    assert list(phases) == [vi.PHASE_TRAIN, vi.PHASE_REWRITE, vi.PHASE_VERIFY]
    value, detail, stamp = world.builds[-1]
    assert (value, stamp) == (vi.READY, (vi.READY_AT, vi.AUDITED_AT))
    assert "phase" not in detail and detail["prune"] == g
    # A read probes one cluster: its group's, beside the fresh tier.
    assert set(world.reads) == {(1, 25)}


async def test_a_rewrite_stopped_between_its_insert_and_its_delete_holds_no_row_twice(
    world: _World,
) -> None:
    """A turn stopped once it inserted a batch into its clusters, before it deleted the
    rows it moved: the next turn deletes them and inserts none again."""
    world.serve(1, (6, 8))
    cents = await ivf_build._Turn(world.state(vi.CLUSTERING), _env()).centroids(1, {})
    assert cents is not None
    stopped = [store.moved_row(store.FACTS, r, 6) for r in world.rows[:7]]
    world.rows += stopped
    turn = ivf_build._Turn(world.state(vi.CLUSTERING), _env())

    assert await ivf_build.move_rows(turn, cents, (6, 8), value=vi.CLUSTERING) is True
    assert len(world.rows) == ROWS and len(world.in_range((6, 8))) == ROWS
    assert len({_key(r) for r in world.rows}) == ROWS
    assert all(r in world.rows for r in stopped)


async def test_a_check_below_the_floor_raises_the_multiplier_then_the_probes_then_fails(
    world: _World,
) -> None:
    """The clustered read finds nothing: the multiplier doubles to its cap, then the
    probes double while the clusters they read stay below the scan threshold, and the
    build fails, counted under its copy, with no `generation` row naming its clusters."""
    world.miss = True
    trained = world.state(vi.CLUSTERING, phase=vi.PHASE_TRAIN, rows=ROWS)

    assert await ivf_build.turn(trained, _env()) == vi.FAILED
    # Two clusters of 40 rows stay below the threshold of 100; three would pass it.
    assert list(dict.fromkeys(world.reads)) == [(1, 25), (1, 50), (1, 100), (2, 100)]
    value, detail, _stamp = world.builds[-1]
    assert (value, detail["reason"], detail["prune"]) == (vi.FAILED, vi.RECALL_CHECK_FAILED, 2)
    assert detail["recall"] == {"value": 0.0, "key": 0.0}
    assert (detail["probes"], detail["codes_multiplier"]) == (2, 100)
    assert world.failed == [(ivf_build.FACTS.table_name, vi.RECALL_CHECK_FAILED)]
    assert world.generation == ("", {})


async def test_a_purge_empties_the_generation_row_deletes_the_centroids_and_begins_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge request after the build began: no read routes by a centroid that may be
    the mean of a vector it removed, and the build begins again from its fill, here
    `ready` as one cluster, its next generation numbered above the one it deleted."""
    world.serve(1, (6, 8))

    async def batch_end(*args: Any, **kw: Any) -> tuple[str, bool]:
        return "", True

    async def dead_keys(*args: Any, **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(store, "batch_end", batch_end)
    monkeypatch.setattr(store, "dead_keys", dead_keys)
    monkeypatch.setattr(ivf_build.thresholds, "scan_rows", lambda cls: 10 * ROWS)
    state = world.state(vi.READY, generation=1)._replace(purge_age_ms=1000)
    assert state.purged_since_start()

    assert await ivf_build.turn(state, _env()) == vi.READY
    assert world.generation == ("", {}) and world.generations == {}
    (begun,) = [d for _value, d, stamp in world.builds if vi.STARTED_AT in stamp]
    assert (begun["phase"], begun["numbered"]) == (vi.PHASE_FILL, 1)
    value, detail, _stamp = world.builds[-1]
    assert (value, detail["reason"], detail["prune"]) == (vi.READY, ivf_build.ONE_CLUSTER, 2)


def _clustered(world: _World) -> None:
    """Each group's rows in its cluster of generation 1 (ids 6 to 8)."""
    for r in world.rows:
        r["cid"] = 6 + int(r["memory_key"][1])


async def test_a_check_the_budget_cuts_goes_on_from_the_neighbours_it_kept(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass's budget runs out after five exact reads: the build stays `verifying`
    with their neighbours in its row, and the next pass reads every other sampled
    vector's once, none of those five again, and serves the generation."""
    _clustered(world)
    world.serve(1, (6, 8))
    world.generation = ("", {})  # trained and moved, not served yet
    fake = store.exact_neighbours
    read: list[Any] = []

    async def exact_neighbours(*args: Any, of: Any, **kw: Any) -> Any:
        read.append(of)
        return await fake(*args, of=of, **kw)

    monkeypatch.setattr(store, "exact_neighbours", exact_neighbours)
    verifying = world.state(
        vi.VERIFYING, phase=vi.PHASE_VERIFY, generation=1, **{methods.FILED_IDS: [6, 8]}
    )
    cut = _env()
    monkeypatch.setattr(cut, "spent", lambda: len(read) >= 5)

    assert await ivf_build.turn(verifying, cut) == vi.VERIFYING
    value, detail, _stamp = world.builds[-1]
    assert value == vi.VERIFYING and len(detail[ivf_build.RECALL_REFERENCE]) == len(read) == 5

    assert await ivf_build.turn(world.state(vi.VERIFYING, **detail), _env()) == vi.READY
    assert len(read) == len(set(read)) == len(ivf_build.FACTS.legs) * vi.RECALL_SAMPLE_VECTORS
    assert methods.generation_of(world.generation[0]) == 1
    assert world.generation[1]["recall"] == {"value": 1.0, "key": 1.0}
    value, detail, _stamp = world.builds[-1]
    assert value == vi.READY and ivf_build.RECALL_REFERENCE not in detail


async def test_old_generations_are_deleted_a_hold_after_the_serve_whatever_the_moves_since(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fresh tier's moves rewrite the build row each batch, so its age stays short:
    the generations below the serving one are deleted once the hold has passed since
    the serve stamped `ready_at`."""
    pruned: list[tuple[int, int]] = []

    async def delete_generations_below(*args: Any, generation: int, keep: int) -> None:
        pruned.append((generation, keep))

    monkeypatch.setattr(vector_centroids, "delete_generations_below", delete_generations_below)
    _clustered(world)
    world.serve(2, (6, 8))
    ready = world.state(vi.READY, prune=2)
    hold_ms = build.unread_after_ms()
    assert ready.build_age_ms < hold_ms

    for ready_ms, deleted in ((hold_ms - 1, []), (hold_ms, [(2, 2)])):
        aged = ready._replace(ages_ms={**ready.ages_ms, vi.READY_AT: ready_ms})
        assert await ivf_build.turn(aged, _env()) == vi.READY
        assert pruned == deleted
    assert "prune" not in world.builds[-1][1]


async def test_a_ready_copy_moves_its_fresh_tier_once_it_holds_a_clusters_rows(
    world: _World,
) -> None:
    for r in world.rows:  # the first two groups in their clusters, the third fresh
        group = int(r["memory_key"][1])
        r["cid"] = 0 if group == 2 else 6 + group
    world.serve(1, (6, 8))
    assert sum(r["cid"] == 0 for r in world.rows) == CLUSTER_ROWS

    assert await ivf_build.turn(world.state(vi.READY), _env()) == vi.READY
    assert len(world.in_range((6, 8))) == len(world.rows) == ROWS
    # Not due for its audit: no write but the batches' stamps.
    assert {value for value, _d, _s in world.builds} == {vi.READY}


class _Sweep:
    """Three namespaces whose memory copy holds rows: one still `ivf`, one whose method
    row left it long ago, and one with no state row."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, failing: str = "", spends: str = ""
    ) -> None:
        self.deleted: list[str] = []
        self.emptied: list[str] = []
        self.reads: list[tuple[str, str]] = []
        # Whether the pass's budget is spent: once the namespace `spends` is cleared.
        self.spent = False

        async def namespaces(copy: Any, *, after: tuple[str, str]) -> list[tuple[str, str]]:
            self.reads.append(after)
            return [n for n in [(ORG, "kept"), (ORG, "left"), (ORG, "unstated")] if n > after]

        async def delete_namespace(copy: Any, org: str, ns: str) -> None:
            if ns == failing:
                raise RuntimeError("refused")
            self.deleted.append(ns)
            self.spent = ns == spends

        async def delete_other_generations(org: str, ns: str, *args: Any, **kw: Any) -> None:
            pass

        async def write_slot(spec: Any, org: str, ns: str, *args: Any, **kw: Any) -> None:
            self.emptied.append(ns)

        monkeypatch.setattr(store, "namespaces", namespaces)
        monkeypatch.setattr(store, "delete_namespace", delete_namespace)
        monkeypatch.setattr(vector_centroids, "delete_other_generations", delete_other_generations)
        monkeypatch.setattr(index_state, "write_slot", write_slot)

    @staticmethod
    def states() -> list[vi.IndexState]:
        old = 24 * 3600 * 1000
        return [
            vi.index_state({"org": ORG, "namespace": "kept", "method": vi.IVF}),
            vi.index_state(
                {"org": ORG, "namespace": "left", "method": "hnsw", "method_age_ms": old}
            ),
        ]


async def test_the_sweep_clears_the_namespaces_that_left_ivf_past_one_whose_delete_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = _Sweep(monkeypatch, failing="left")
    later = time.monotonic() + 60

    outcome, cut = await ivf_build.sweep(ivf_build.FACTS, sweep.states(), deadline=later)
    assert (dict(outcome), cut) == ({"errors": 1, "swept": 1}, None)
    assert sweep.deleted == ["unstated"] and sweep.emptied == []

    sweep = _Sweep(monkeypatch)
    outcome, cut = await ivf_build.sweep(ivf_build.FACTS, sweep.states(), deadline=later)
    assert (dict(outcome), cut) == ({"swept": 2}, None)
    assert sweep.deleted == ["left", "unstated"] and sweep.emptied == ["left"]

    sweep = _Sweep(monkeypatch)
    spent = time.monotonic() - 1
    outcome, cut = await ivf_build.sweep(ivf_build.FACTS, sweep.states(), deadline=spent)
    assert (dict(outcome), cut) == ({}, store.FIRST_NAMESPACE)
    assert sweep.deleted == [] and sweep.reads == []


async def test_a_sweep_the_budget_cut_goes_on_from_the_namespace_it_stopped_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sweep = _Sweep(monkeypatch, spends="left")
    later = time.monotonic() + 60
    monkeypatch.setattr(
        ivf_build, "time", SimpleNamespace(monotonic=lambda: later + 1 if sweep.spent else 0.0)
    )

    outcome, cut = await ivf_build.sweep(ivf_build.FACTS, sweep.states(), deadline=later)
    assert (dict(outcome), cut) == ({"swept": 1}, (ORG, "left"))
    sweep.spent = False
    outcome, cut = await ivf_build.sweep(
        ivf_build.FACTS, sweep.states(), deadline=later, after=(ORG, "left")
    )
    assert (dict(outcome), cut) == ({"swept": 1}, None)
    assert sweep.deleted == ["left", "unstated"] and sweep.emptied == ["left"]
    assert sweep.reads == [store.FIRST_NAMESPACE, (ORG, "left")]


async def test_a_failed_sweep_costs_no_turn_and_one_the_budget_cut_goes_on_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Sweep(monkeypatch, failing="left")
    turned: list[str] = []

    async def turn(state: vi.IndexState, env: ivf_build.Pass) -> str:
        turned.append(state.namespace)
        return vi.READY

    async def read_below(client: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    async def flights() -> budget.Flights:
        return budget.Flights()

    async def copy_states(spec: Any, **_: Any) -> list[vi.IndexState]:
        # The memory plane's states are its scopes' units: the build reads the copy's.
        return _Sweep.states()

    monkeypatch.setattr(ivf_build, "turn", turn)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)
    monkeypatch.setattr(ivf_build, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(index_state, "copy_states", copy_states)
    monkeypatch.setattr(budget, "switched_off", lambda: False)
    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(ivf_build, "_swept", {})
    monkeypatch.setattr(ivf_build, "_sweep_after", {})

    after = build.AfterPass(_Sweep.states(), time.monotonic(), [], flights)
    outcome = await ivf_build.run_once(ivf_build.FACTS, after)
    assert outcome == {"ivf.errors": 1, "ivf.swept": 1, "ivf.ready": 1} and turned == ["kept"]
    assert store.FACTS.table in ivf_build._swept

    ivf_build._swept.clear()
    spent = build.AfterPass(
        _Sweep.states(), time.monotonic() - build.PASS_BUDGET_SECONDS - 1, [], flights
    )
    await ivf_build.run_once(ivf_build.FACTS, spent)
    assert store.FACTS.table not in ivf_build._swept
    assert ivf_build._sweep_after == {store.FACTS.table: store.FIRST_NAMESPACE}

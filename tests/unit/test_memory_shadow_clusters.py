"""A derived shadow's memories clustered within their label sets
(`server/memory/app/shadow_clusters.py`): the gate, the copy rows a write gives them,
the build's training, rewrite and recall check, the read of their clusters, a purge
request of a shadow, a user erasure that reaches one, the sweep of a shadow's copy, and
the turns that retire, purge, prune, fail or begin the build again.

A defect these fail on: a gate that names another migration than its file; a shadow's
copy row outside its memory's label set, or another namespace's row outside set 0; a
fill that stamps no set; a shadow left out of the fact writer's `ivf` namespaces while
its target's scope `derived` is `ivf`, or taken where only a namespace's own copy is
asked for; a set trained on another set's rows, or runs of ids that overlap or leave a
gap; a row moved into another set's cluster, or a set no run holds read for a move; a
training begun while a read may route by a generation the shadow served; a build under
way that, begun again, waits for a slot of its own; a recall check whose exact side is
not the rows the label predicate gives a reader of the set, that counts the sampled row
as its own neighbour, raises the probes before the codes multiplier, reads again a set
the probes no longer widen, serves below the floor, samples again what a cut check kept
while every sampled row is live, or binds the kept keys in a form their parameter's type
does not parse; a shadow's clusters read while its scope is scanned, or by a build of
another reset; a shadow's purge request dropped, written under the shadow's own name,
written for an index whose plane builds no shadow or a target whose derived method is
not `ivf`, or a windowed one written as an immediate purge; a user erasure that resets a
shadow rather than its target, or leaves the copy rows of either or the target's build
row; a sweep that deletes a shadow's copy while its target's scope still takes it; a
retire that deletes the copy or the centroids while a write or a read may take them, or
leaves either; a purge since the build began, or a closed window, that keeps the
scope's centroids, or an open window or an earlier request that drops them; a prune
before no read routes by what it deletes; a failed build begun again before its retry
period, or a ready one that names no generation left as it is; an hourly look that
misses a set grown, a fresh tier outgrown or a generation lost, or whose walk the budget
cut starts again from the first key in the next pass or stamps the look done; a progress
base that counts rows no rewrite moves; a failure not counted; a pass that reads each
due target's unit in a statement of its own;
and a stamp that writes a fill's cursor or a check's recall reference, at a batch the
fill copies, a check's end or a purge, or a cut check or fill whose reset moved that
writes the row at all; a fill that ends past a batch it copied and leaves the next pass
no cursor, or one that keeps a batch's start before its stamp read the reset.
"""

from __future__ import annotations

import json
import time
import types
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from server.core import instances, naming, org_registry
from server.core.vectors.index import budget, build, methods, thresholds, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.core.vectors.index.copy_fill import FILL_SET_ID
from server.erasure.app import saga_steps
from server.knowledge.app import shadow_routers, shadow_training
from server.knowledge.domain import shadow_clusters as domain
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.app import shadow_clusters as app
from server.memory.app import vector_ivf_build
from server.memory.domain import vector_copy as copies
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX
from server.memory.store import copy_writes
from server.memory.store import vector_copy as store
from server.settings import VECTOR_ORG_BUILDS_SETTING, settings

ROOT = Path(__file__).resolve().parents[2]
ORG, TARGET, MODEL = "acme", "team", "m"
SHADOW = naming.shadow_of(TARGET)


def _unit(*rows: Sequence[float]) -> np.ndarray:
    matrix = np.asarray(rows, dtype=np.float32)
    return matrix / np.linalg.norm(matrix, axis=1, keepdims=True)


def test_the_gate_is_the_migration_file_that_names_it() -> None:
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{copies.MEMORY_SHADOW_MIGRATION}_*.sql")
    assert "MEMORY_SHADOW_MIGRATION" in path.read_text()


def _version(namespace: str, **over: Any) -> dict[str, Any]:
    """A servable `loom.memory_embeddings` row with both vectors, of label set 7."""
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        "agent": "bot",
        "user_id": "u-1",
        "session_id": "-",
        "scope": "shared",
        "embedding_model": MODEL,
        "memory_key": "deploy_window",
        "version": 7,
        "created_at": 1,
        "embedding": [0.1, 0.2, 0.3],
        "embedding_dim": 3,
        "memory_key_embedding": [0.3, 0.2, 0.1],
        "memory_key_embedding_dim": 3,
        "status": "active",
        "memory_type": "fact",
        "tombstoned_at": None,
        "label_set_id": 7,
    }
    return {**row, **over}


def test_a_shadow_s_memory_is_copied_into_its_label_set_and_any_other_into_set_0() -> None:
    bands = {(ORG, SHADOW): 0, (ORG, TARGET): 64}
    rows = copies.copy_rows([_version(SHADOW), _version(TARGET)], bands=bands, key_leg=True)
    assert [(r["namespace"], r["leg"], r["set_id"], r["band"]) for r in rows] == [
        (SHADOW, "value", 7, 0),
        (SHADOW, "key", 7, 0),
        (TARGET, "value", 0, 64),
        (TARGET, "key", 0, 64),
    ]
    # A fill stamps the same set from the base row as a write does. No writer copies a
    # shadow's chunks, so a chunk's copy row is in set 0.
    assert FILL_SET_ID in store.FACTS.fill and FILL_SET_ID not in store.CHUNKS.fill
    assert "label_set_id" in FILL_SET_ID


async def test_the_fact_writer_copies_a_shadow_while_its_target_s_derived_scope_is_ivf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fact writer copies the shadow of a target whose scope `derived` is `ivf`, in
    the shared buckets, since a shadow has no `band` row; the chunk writer takes no
    shadow, whose chunks no build clusters."""

    async def slot_values(spec: Any, org: str) -> index_state.SlotValues:
        return index_state.SlotValues(
            {
                (TARGET, vi.METHOD): vi.IVF,
                (TARGET, copy_writes.BAND_SLOT): "64",
                ("ops", methods.MEMORY_SHADOW_METHOD_SLOT): vi.IVF,
                ("lab", methods.MEMORY_SHADOW_METHOD_SLOT): "exact",
            }
        )

    monkeypatch.setattr(copy_writes.index_state, "slot_values", slot_values)
    ops, lab = naming.shadow_of("ops"), naming.shadow_of("lab")
    rows = [{"org": ORG, "namespace": ns} for ns in (TARGET, ops, lab)]

    facts = await copy_writes.ivf_bands(rows, MEMORY_INDEX, band_slot=copy_writes.BAND_SLOT)
    chunks = await copy_writes.ivf_bands(
        rows, MEMORY_CHUNK_INDEX, band_slot=copy_writes.CHUNK_BAND_SLOT
    )

    assert facts == {(ORG, TARGET): 64, (ORG, ops): 0}
    assert (ORG, ops) not in chunks and (ORG, lab) not in chunks


def _turn(
    detail: dict[str, Any] | None = None,
    *,
    build_value: str = vi.CLUSTERING,
    slots: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    **state_row: Any,
) -> Any:
    """A target's turn whose pass has time left, over its build row's `detail`, the
    state read with the fields of `state_row` too."""
    state = vi.index_state(
        {
            "org": ORG,
            "namespace": TARGET,
            "build": build_value,
            "build_detail": json.dumps({"method": vi.IVF, "model": MODEL, **(detail or {})}),
            **state_row,
        }
    )
    env = types.SimpleNamespace(
        kind=vector_ivf_build.FACTS,
        model=MODEL,
        dim=2,
        deadline=time.monotonic() + 600,
        spent=lambda: False,
    )
    return app._Turn(env, slots or {}, state)  # type: ignore[arg-type]


async def test_training_samples_each_set_alone_and_lays_the_runs_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build trains through the shadows' shared `train_sets` with its own copy's
    sampler: each planned set is sampled from its own key range; a set whose sample gives
    no two clusters takes none, and the next set's run starts where the last one ended."""
    rng = np.random.default_rng(1)
    centres = {4: [[1, 0], [0, 1]], 9: [[1, 1]], 11: [[-1, 0], [0, -1], [-1, -1]]}
    sampled: list[tuple[int, int]] = []

    async def sample_set(org: str, shadow: str, *, set_id: int, of: int, **_: Any) -> np.ndarray:
        assert (org, shadow) == (ORG, SHADOW)
        sampled.append((set_id, of))
        points = [np.asarray(c) + rng.normal(0, 0.01, 2) for c in centres[set_id] for _ in range(8)]
        return np.asarray(points[:1] if set_id == 9 else points, dtype=np.float32)

    monkeypatch.setattr(store, "sample_set", sample_set)
    planned = [domain.SetRun(4, 5, 6), domain.SetRun(9, 7, 8), domain.SetRun(11, 9, 11)]
    rows = {4: 400, 9: 300, 11: 600}

    async def train(planned: list[domain.SetRun], deadline: float) -> domain.Trained | None:
        return await shadow_training.train_sets(
            ORG,
            SHADOW,
            planned,
            rows,
            model=MODEL,
            dim=2,
            generation=3,
            deadline=deadline,
            sample=store.sample_set,
        )

    trained = await train(planned, time.monotonic() + 30)

    assert trained is not None
    assert sampled == [(4, 400), (9, 300), (11, 600)]
    assert trained.runs == [domain.SetRun(4, 5, 6), domain.SetRun(11, 7, 9)]
    assert list(trained.ids) == [5, 6, 7, 8, 9] and trained.matrix.shape == (5, 2)
    # Each cluster's rows are estimated from its own set's sample.
    assert sum(trained.rows[:2]) == 400 and sum(trained.rows[2:]) == 600
    # No set's sample gives two clusters: none is trained.
    assert await train(planned[1:2], 0.0) is None


async def test_a_trained_build_counts_only_the_rows_of_the_sets_it_clusters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The build row records the rows of the sets the generation clusters, which the
    scope's status reports the rewrite's progress as a share of: set 0 and a set read
    whole hold rows no rewrite moves, so with them the progress would stop short."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 100)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 50)
    t = _turn({"phase": vi.PHASE_TRAIN})
    written: list[dict[str, Any]] = []

    async def set_sizes(org: str, shadow: str, **_: Any) -> dict[int, dict[int, int]]:
        return {0: {0: 500}, 1: {0: 300}, 2: {0: 20}}

    async def latest_generation(*a: Any, **kw: Any) -> int:
        return 0

    async def train_sets(
        org: str, shadow: str, planned: list[domain.SetRun], rows: Any, **_: Any
    ) -> domain.Trained:
        assert [run.set_id for run in planned] == [1]
        matrix = _unit([1, 0], [0, 1])
        return domain.Trained([domain.SetRun(1, 1, 2)], np.array([1, 2]), matrix, [150, 150], 64)

    async def write_generation(*a: Any, **kw: Any) -> None:
        return None

    async def stamp_start(self: Any, value: str = vi.CLUSTERING) -> bool:
        return True

    async def write(self: Any, value: str, *stamp: str) -> str:
        written.append(dict(self.detail))
        return value

    monkeypatch.setattr(store, "set_sizes", set_sizes)
    monkeypatch.setattr(vector_centroids, "latest_generation", latest_generation)
    monkeypatch.setattr(vector_centroids, "write_generation", write_generation)
    monkeypatch.setattr(shadow_training, "train_sets", train_sets)
    monkeypatch.setattr(app._Turn, "stamp_start", stamp_start)
    monkeypatch.setattr(app._Turn, "write", write)

    assert await app._train(t) is None

    (detail,) = written
    assert (detail["phase"], detail["rows"], detail[domain.SETS]) == (
        vi.PHASE_REWRITE,
        300,
        [[1, 1, 2]],
    )


def _memory(set_id: int, key: str, vector: list[float], *, cid: int = 0) -> dict[str, Any]:
    """A copy row of the shadow as the rewrite reads it."""
    return {
        "org": ORG,
        "namespace": SHADOW,
        "embedding_model": MODEL,
        "scope": "shared",
        "set_id": set_id,
        "band": 0,
        "leg": "value",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version": 1,
        "cid": cid,
        "embedding": vector,
    }


async def test_the_rewrite_moves_each_set_s_rows_only_into_its_own_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of set 1 nearest a centroid of set 3 still takes a cluster of set 1's run:
    each set is read as its own key range and moved by its own slice of the generation."""
    t = _turn({"phase": vi.PHASE_REWRITE, "generation": 4, domain.SETS: [[1, 10, 11], [3, 12, 13]]})
    pending = {
        1: [_memory(1, "a", [0.0, 1.0]), _memory(1, "b", [1.0, 0.1], cid=8)],
        3: [_memory(3, "c", [1.0, 0.0])],
    }
    asked: list[tuple[int, tuple[int, int]]] = []
    inserted: list[dict[str, Any]] = []
    deleted: list[tuple[int, tuple[Any, ...]]] = []
    written: list[str] = []

    async def read_generation(org: str, target: str, cls: str, scope: str, **kw: Any) -> Any:
        assert (target, cls, scope, kw["generation"]) == (TARGET, "memory", DERIVED_SCOPE, 4)
        matrix = _unit([1, 0.2], [0.2, 1], [1, 0], [0, 1])
        return vector_centroids.Generation(np.arange(10, 14, dtype=np.uint32), matrix, {})

    async def rewrite_set_rows(
        org: str, shadow: str, *, set_id: int, ids: tuple[int, int], **_: Any
    ) -> list[dict[str, Any]]:
        asked.append((set_id, ids))
        rows, pending[set_id] = pending.get(set_id, []), []
        return rows

    async def held_in_range(*a: Any, **kw: Any) -> set[Any]:
        return set()

    async def insert_moved(copy: Any, moved: list[dict[str, Any]]) -> None:
        inserted.extend(moved)

    async def delete_moved(copy: Any, org: str, shadow: str, *, moved: list[Any], **_: Any) -> None:
        deleted.extend(moved)

    async def stamp_start(self: Any, value: str = vi.CLUSTERING) -> bool:
        return True

    async def write(self: Any, value: str, *stamp: str) -> str:
        written.append(value)
        return value

    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)
    for name, fake in (
        ("rewrite_set_rows", rewrite_set_rows),
        ("held_in_range", held_in_range),
        ("insert_moved", insert_moved),
        ("delete_moved", delete_moved),
    ):
        monkeypatch.setattr(store, name, fake)
    monkeypatch.setattr(app._Turn, "stamp_start", stamp_start)
    monkeypatch.setattr(app._Turn, "write", write)

    assert await app._rewrite(t) is None

    assert [s for s, _ids in asked] == [1, 1, 3, 3]
    assert {s: ids for s, ids in asked} == {1: (10, 11), 3: (12, 13)}
    by_key = {r["memory_key"]: (r["set_id"], r["cid"]) for r in inserted}
    assert by_key == {"a": (1, 11), "b": (1, 10), "c": (3, 12)}
    # The former rows go by key, former cluster and band: a shadow's rows are in band 0.
    assert {r["band"] for r in inserted} == {0}
    assert sorted((cid, band, key[4]) for cid, band, key in deleted) == [
        (0, 0, "a"),
        (0, 0, "c"),
        (8, 0, "b"),
    ]
    assert t.detail["phase"] == vi.PHASE_VERIFY and written == [vi.VERIFYING]


async def test_training_waits_while_a_read_may_route_by_a_generation_the_shadow_served() -> None:
    """A build that named no generation less than `unread_after_ms` ago trains nothing
    yet: a read that routed by the generation it served would miss a moved row."""
    named = {"value": "", "detail": {}, "age_ms": 0}
    t = _turn(
        {"phase": vi.PHASE_TRAIN},
        slots={(ORG, TARGET, methods.MEMORY_SHADOW_GENERATION_SLOT): named},
    )
    assert await app._phases(t) == vi.CLUSTERING
    assert t.detail["phase"] == vi.PHASE_TRAIN
    assert not t.unread()
    named["age_ms"] = build.unread_after_ms()
    assert t.unread()


class _Copy:
    """The shadow's copy a recall check reads: each set's sampled rows, an exact answer
    per vector, and a clustered answer that holds the exact neighbours only once the
    codes multiplier and the probed clusters reach what it `needs`."""

    def __init__(self, *, multiplier: int = 1, probes: int = 1, sampled: int = 1) -> None:
        self.multiplier, self.probes, self.sampled = multiplier, probes, sampled
        self.samples = 0
        self.live: set[store.SetKey] | None = None
        self.exact_reads: list[list[tuple[str, int]]] = []
        self.routed: list[tuple[int, int, list[tuple[str, int]], list[Any]]] = []

    def rows(self, set_id: int) -> list[tuple[store.SetKey, list[float]]]:
        return [
            ((set_id, "shared", "bot", "-", "-", f"own{set_id}-{i}", 1, "value"), [1.0, 0.0])
            for i in range(self.sampled)
        ]

    async def sample(self, org: str, shadow: str, *, set_id: int, **_: Any) -> list[Any]:
        self.samples += 1
        return self.rows(set_id)

    async def vectors(
        self, org: str, shadow: str, *, keys: Sequence[store.SetKey], **_: Any
    ) -> dict[store.SetKey, list[float]]:
        held = {key: v for s in (1, 2) for key, v in self.rows(s)}
        live = held.keys() if self.live is None else self.live
        return {k: held[k] for k in keys if k in held and k in live}

    async def candidates(
        self,
        org: str,
        *,
        scope: str,
        pairs: Sequence[tuple[str, int]] = (),
        clusters: Sequence[tuple[str, int, int]] = (),
        multiplier: float | None,
        exact: bool = False,
        **_: Any,
    ) -> list[dict[str, Any]]:
        assert scope == "shared"
        own = [
            {
                "agent": "bot",
                "user_id": "-",
                "session_id": "-",
                "memory_key": key[5],
                "distance": 0.0,
            }
            for key, _v in self.rows(1)
        ]
        near = [
            {
                "agent": "bot",
                "user_id": "-",
                "session_id": "-",
                "memory_key": f"n{i}",
                "distance": 0.1 + i / 100,
            }
            for i in range(vi.RECALL_NEIGHBOURS)
        ]
        if exact:
            self.exact_reads.append(list(pairs))
            return own + near
        probed = sum(1 for _ns, _s, c in clusters if c)
        self.routed.append((int(multiplier or 0), probed, list(pairs), list(clusters)))
        return own + (
            near if multiplier and multiplier >= self.multiplier and probed >= self.probes else []
        )


def _clusters() -> tuple[domain.ShadowClusters, list[domain.SetRun]]:
    runs = [domain.SetRun(1, 10, 13)]
    ids = np.arange(10, 14, dtype=np.uint32)
    matrix = _unit([1, 0], [0.9, 0.1], [0.1, 0.9], [0, 1])
    sizes = dict.fromkeys(range(10, 14), 10)
    return domain.ShadowClusters(5, domain.by_set(5, ids, matrix, sizes, runs)), runs


def _recall_copy(monkeypatch: pytest.MonkeyPatch, copy: _Copy) -> None:
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 25)
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 1_000)
    monkeypatch.setattr(store, "set_recall_sample", copy.sample)
    monkeypatch.setattr(store, "set_recall_vectors", copy.vectors)
    monkeypatch.setattr(store, "shadow_candidates", copy.candidates)


@pytest.mark.parametrize(
    ("needs", "verdict", "multiplier", "probes"),
    [
        ((25, 1), vector_ivf_build.PASSED, 25, 1),
        ((vector_ivf_build.MAX_CODES_MULTIPLIER, 4), vector_ivf_build.PASSED, 100, 4),
        ((vector_ivf_build.MAX_CODES_MULTIPLIER, 99), vi.FAILED, 100, 4),
    ],
    ids=["first-read", "multiplier-then-probes", "no-wider-read"],
)
async def test_the_recall_check_raises_the_codes_multiplier_then_the_probes(
    monkeypatch: pytest.MonkeyPatch,
    needs: tuple[int, int],
    verdict: str,
    multiplier: int,
    probes: int,
) -> None:
    """The exact side reads the rows the label predicate gives a reader of the set (set 0
    and the set) at full precision; the clustered side reads set 0 whole and the set
    within its probed clusters; the sampled row is no neighbour of its own. Below the
    floor the multiplier doubles to its cap before the probes widen."""
    copy = _Copy(multiplier=needs[0], probes=needs[1])
    _recall_copy(monkeypatch, copy)
    clusters, runs = _clusters()

    checked = await app.check_recall(_turn(), clusters, runs, {1: 40}, spent=lambda: False)

    assert (checked.verdict, checked.multiplier, checked.probes) == (verdict, multiplier, probes)
    assert checked.recall == (0.0 if verdict == vi.FAILED else 1.0)
    assert copy.exact_reads == [[(SHADOW, 0), (SHADOW, 1)]]
    reads = [(m, p) for m, p, _pairs, _clusters in copy.routed]
    assert reads == sorted(reads)  # neither the multiplier nor the probes ever fall
    widened = [m for m, p in reads if p > 1]
    assert all(m == vector_ivf_build.MAX_CODES_MULTIPLIER for m in widened)
    for _m, _p, pairs, probed in copy.routed:
        assert pairs == [(SHADOW, 0)]
        assert {(ns, s) for ns, s, _c in probed} == {(SHADOW, 1)} and (SHADOW, 1, 0) in probed


async def test_the_recall_check_reads_again_only_the_sets_the_probes_widen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A doubled multiplier reads every set again; past its cap the probes double, and
    only the samples of the sets they widen are read again: a set whose every cluster is
    probed keeps the recall it measured."""
    copy = _Copy(multiplier=vector_ivf_build.MAX_CODES_MULTIPLIER, probes=4)
    _recall_copy(monkeypatch, copy)
    runs = [domain.SetRun(1, 10, 13), domain.SetRun(2, 14, 15)]
    ids = np.arange(10, 16, dtype=np.uint32)
    matrix = _unit([1, 0], [0.9, 0.1], [0.1, 0.9], [0, 1], [1, 0], [0, 1])
    sizes = dict.fromkeys(range(10, 16), 10)
    clusters = domain.ShadowClusters(5, domain.by_set(5, ids, matrix, sizes, runs))

    checked = await app.check_recall(_turn(), clusters, runs, {1: 40, 2: 40}, spent=lambda: False)

    assert (checked.verdict, checked.probes) == (vi.FAILED, 4)
    probed = {
        s: [p for _m, p, _pairs, routed in copy.routed if {r[1] for r in routed} == {s}]
        for s in (1, 2)
    }
    # Set 2's two clusters are probed whole at two probes: it is not read at four.
    assert probed == {1: [1, 1, 1, 2, 4], 2: [1, 1, 1, 2]}


async def test_a_recall_check_the_budget_cut_goes_on_from_its_kept_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check cut after its first exact scan keeps its sample and that scan in the build
    row's detail; the next pass reads the sampled vectors again by key and scans only the
    rest. A kept key the copy holds live no more is sampled again."""
    copy = _Copy(sampled=2)
    _recall_copy(monkeypatch, copy)
    clusters, runs = _clusters()
    t = _turn()
    calls = iter([False, True])

    cut = await app.check_recall(t, clusters, runs, {1: 40}, spent=lambda: next(calls))

    assert cut.verdict == vector_ivf_build.SPENT and cut.recall is None
    kept = t.detail[app.RECALL_REFERENCE]
    assert [k[0] for k in kept["keys"]] == [1, 1] and len(kept["exact"]) == 1
    assert copy.samples == 1 and len(copy.exact_reads) == 1

    done = await app.check_recall(t, clusters, runs, {1: 40}, spent=lambda: False)

    assert done.verdict == vector_ivf_build.PASSED
    assert copy.samples == 1 and len(copy.exact_reads) == 2
    assert len(t.detail[app.RECALL_REFERENCE]["exact"]) == 2

    copy.live = {tuple(kept["keys"][0])}  # type: ignore[arg-type]
    again = await app.check_recall(t, clusters, runs, {1: 40}, spent=lambda: False)
    assert again.verdict == vector_ivf_build.PASSED
    assert copy.samples == 2 and len(copy.exact_reads) == 4


def _values(*, method: str = vi.IVF, clustered: bool = True, named: str = "") -> Any:
    """An org's state whose target's scope `derived` is `method`, its build `ready`,
    of the target's current reset or not (`clustered`), naming the generation `named`."""
    built = (TARGET, methods.MEMORY_SHADOW_BUILD_SLOT)
    return index_state.SlotValues(
        {
            (TARGET, methods.MEMORY_SHADOW_METHOD_SLOT): method,
            built: vi.READY,
            (TARGET, methods.MEMORY_SHADOW_GENERATION_SLOT): named,
        },
        clustered=[built] if clustered else [],
    )


@pytest.fixture
def generation(monkeypatch: pytest.MonkeyPatch):
    """The generation 4 of the target's scope `derived`, of set 1's run, as its
    `generation` row and the store hold it."""
    shadow_routers.reset_cache()
    named = methods.generation_value(4, "ab")
    record = {domain.SETS: [[1, 10, 11]], domain.FRESH: [[1, 3]], "codes_multiplier": 40}

    async def read_slots(spec: Any, slots: Sequence[str], **_: Any) -> list[dict[str, Any]]:
        held = {
            methods.MEMORY_SHADOW_GENERATION_SLOT: {"value": named, "detail": record},
            methods.MEMORY_SHADOW_BUILD_SLOT: {"value": vi.READY, "detail": {}},
        }
        return [{"slot": slot, **held[slot]} for slot in slots]

    async def read_generation(*a: Any, **kw: Any) -> vector_centroids.Generation:
        matrix = _unit([1, 0], [0, 1])
        return vector_centroids.Generation(np.array([10, 11], np.uint32), matrix, {10: 5, 11: 5})

    monkeypatch.setattr(app.index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 25)
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 1_000)
    yield named
    shadow_routers.reset_cache()


async def test_a_search_routes_a_shadow_s_clustered_sets_by_its_serving_generation(
    generation: str,
) -> None:
    value = app.serving(SHADOW, _values(named=generation))
    clusters = await app.clusters_of(ORG, SHADOW, model=MODEL, value=value or "")

    assert value == generation and clusters is not None
    assert app.multiplier_of(clusters) == 40
    pairs = [(SHADOW, 0), (SHADOW, 1), (SHADOW, 2)]
    whole, probed = await app.routed(SHADOW, pairs, clusters, [1.0, 0.0])
    assert whole == [(SHADOW, 0), (SHADOW, 2)]
    assert probed == [(SHADOW, 1, 0), (SHADOW, 1, 10)]


@pytest.mark.parametrize("case", ["scan", "older_reset", "one_cluster"])
async def test_a_shadow_without_clusters_to_route_by_is_read_whole_or_scanned(
    generation: str, case: str
) -> None:
    """A shadow whose scope `derived` is a scan, or whose `ivf` build is of an older
    reset, has its memories scanned. One served as one cluster is read whole, by set."""
    values = _values(
        method="exact" if case == "scan" else vi.IVF,
        clustered=case != "older_reset",
        named="" if case == "one_cluster" else generation,
    )
    value = app.serving(SHADOW, values)

    if case == "one_cluster":
        assert value == ""
        clusters = await app.clusters_of(ORG, SHADOW, model=MODEL, value=value)
        assert clusters is None and app.multiplier_of(clusters) == 25
        pairs = [(SHADOW, 0), (SHADOW, 1)]
        assert await app.routed(SHADOW, pairs, clusters, [1.0, 0.0]) == (pairs, [])
    else:
        assert value is None
    assert app.serving(SHADOW, None) is None


async def test_a_shadow_s_rows_by_set_are_its_copy_s_once_filled_else_its_memories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A filled copy's rows of each set count every cluster of the set, its fresh tier
    among them; before a fill they are those the build copies from the shadow's live
    memories, read under the target's name."""

    async def set_sizes(org: str, shadow: str, *, model: str) -> dict[int, dict[int, int]]:
        assert (org, shadow, model) == (ORG, SHADOW, MODEL)
        return {0: {0: 4}, 3: {0: 2, 11: 5, 12: 6}}

    async def set_source_rows(org: str, shadow: str, *, model: str) -> dict[int, int]:
        assert (org, shadow, model) == (ORG, SHADOW, MODEL)
        return {0: 4, 3: 12}

    monkeypatch.setattr(store, "set_sizes", set_sizes)
    monkeypatch.setattr(store, "set_source_rows", set_source_rows)

    assert await app.copy_set_rows(ORG, SHADOW, model=MODEL) == {0: 4, 3: 13}
    assert await app.source_set_rows(ORG, TARGET, model=MODEL) == {0: 4, 3: 12}


class _Purges:
    """The purge statements a request writes; a read of the build unit's state finds no
    row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append((sql, dict(params or {})))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return []


@pytest.mark.parametrize("within", [False, True])
async def test_a_purge_of_a_shadow_is_its_build_unit_s_under_its_target(
    monkeypatch: pytest.MonkeyPatch, within: bool
) -> None:
    """No row is written under a shadow's name: the request is the shadow build's own
    `purge/memory/derived` row of the target, or its `purge_due/memory/derived` row for a
    windowed one, which its build answers once the window closes. Only while the
    target's derived method row says `ivf`, or the state is unread: no writer copies the
    shadow under another method. An index whose plane builds no shadow writes none. With
    every index turned off the request is written still, as for a namespace whose method
    is `ivf`: the copy keeps taking the shadow's rows, and its build answers the row once
    the budget returns."""
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", None)
    method = {"value": vi.IVF}

    async def state(spec: Any, org: str, **_: Any) -> Any:
        if method["value"] is None:
            return None
        row = {"namespace": TARGET, "slot": methods.MEMORY_SHADOW_METHOD_SLOT, **method}
        return types.SimpleNamespace(rows=[row])

    monkeypatch.setattr(index_state, "_state", state)
    ask = index_state.request_purge_within if within else index_state.request_purge
    unit = index_state.sql(MEMORY_INDEX.shadow_unit)
    written = unit.write_purge_due if within else unit.write_purge

    ch = _Purges()
    await ask(MEMORY_INDEX, ORG, SHADOW, actor="process:test", ch=ch)  # type: ignore[arg-type]
    ((sql, params),) = ch.calls
    assert sql == written and sql != index_state.sql(MEMORY_INDEX).write_purge
    assert (params["org"], params["ns"]) == (ORG, TARGET)
    assert MEMORY_INDEX.shadow_unit.slot("purge") == f"purge/memory/{DERIVED_SCOPE}"
    assert MEMORY_INDEX.shadow_unit.slot("purge_due") == f"purge_due/memory/{DERIVED_SCOPE}"

    method["value"] = "exact"
    for spec in (MEMORY_INDEX, MEMORY_CHUNK_INDEX, DOCUMENT_INDEX):
        await ask(spec, ORG, SHADOW, actor="process:test", ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) == 1
    method["value"] = None  # an unread state writes the request
    await ask(MEMORY_INDEX, ORG, SHADOW, actor="process:test", ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) == 2
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    method["value"] = vi.IVF
    await ask(MEMORY_INDEX, ORG, SHADOW, actor="process:test", ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) == 3


async def test_a_user_erasure_resets_a_shadow_s_target_and_deletes_both_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target holds the shadow's state and its centroids of the scope `derived`: the
    resets and the fill waits are the target's, the copy rows of the target and its
    shadow go with every memory centroid of the target, and so does the target's
    `build/memory/derived` row."""
    calls: list[tuple[Any, ...]] = []

    async def fill_wait(spec: Any, org: str, namespaces: Sequence[str] | None) -> float:
        calls.append(("wait", spec.slot("build"), None if namespaces is None else list(namespaces)))
        return 0

    async def namespaces_of_user(org: str, user_id: str) -> list[str]:
        return [SHADOW, "ops"]

    async def pending_drops(spec: Any, org: str) -> list[str]:
        return []

    async def request_reset(
        spec: Any, org: str, namespaces: Sequence[str], *a: Any, **kw: Any
    ) -> None:
        calls.append(("reset", list(namespaces), kw["drop"]))

    async def delete_memory_copies(org: str, names: Sequence[str]) -> int:
        calls.append(("delete", list(names)))
        return 3

    async def delete_index_build_row(org: str, namespaces: Sequence[str], **kw: Any) -> None:
        calls.append(("build row", list(namespaces), kw["table"], kw["slot"]))

    async def sleep(seconds: float) -> None:
        return None

    patch = monkeypatch.setattr
    patch(saga_steps.index_state, "fill_wait_seconds", fill_wait)
    patch(saga_steps.index_vector_steps, "memory_copy_namespaces_of_user", namespaces_of_user)
    patch(saga_steps.index_state, "pending_drops", pending_drops)
    patch(saga_steps.index_state, "request_reset", request_reset)
    patch(saga_steps.memory_steps, "delete_memory_copies", delete_memory_copies)
    patch(saga_steps.ledger_steps, "delete_index_build_row", delete_index_build_row)

    assert await saga_steps._step_delete_memory_copies_by_user(ORG, "u-1", sleep=sleep) == 3

    resets = [c for c in calls if c[0] == "reset"]
    assert resets == [
        ("reset", ["ops", TARGET], vi.DROP_PENDING),
        ("reset", ["ops", TARGET], vi.DROP_DONE),
    ]
    waits = [c for c in calls if c[0] == "wait" and c[2] is not None]
    assert ("wait", f"build/memory/{DERIVED_SCOPE}", ["ops", TARGET]) in waits
    # The copies go, then the targets' shadow build rows, whose recall reference holds
    # keys of the shadows' memories, before the reset that begins the builds again.
    deleted = ("delete", sorted(["ops", naming.shadow_of("ops"), TARGET, SHADOW]))
    build_row = (
        "build row",
        ["ops", TARGET],
        MEMORY_INDEX.state_table,
        f"build/memory/{DERIVED_SCOPE}",
    )
    assert calls[-3:] == [deleted, build_row, resets[1]]


@pytest.mark.parametrize(
    ("method", "age_ms", "built", "swept"),
    [
        (vi.IVF, 10**9, "", 0),  # the scope takes the copy
        ("exact", 0, "", 0),  # a writer may still copy into it
        ("exact", 10**9, vi.READY, 0),  # its build retires it
        ("exact", 10**9, "", 1),
        (None, 0, "", 1),  # the target's rows are gone
    ],
    ids=["ivf", "young", "built", "left", "no-row"],
)
async def test_the_sweep_deletes_a_shadow_s_copy_only_once_nothing_takes_it(
    monkeypatch: pytest.MonkeyPatch, method: str | None, age_ms: int, built: str, swept: int
) -> None:
    """The copy rows go last, as a namespace's do: the sweep finds the shadow by them, so a
    delete of the centroids that fails leaves them for the next sweep."""
    deletes: list[tuple[str, ...]] = []

    async def delete_namespace(copy: Any, org: str, namespace: str) -> None:
        deletes.append(("copy", namespace))

    async def delete_other_generations(org: str, ns: str, cls: str, scope: str, **_: Any) -> None:
        deletes.append(("centroids", ns, cls, scope))

    monkeypatch.setattr(vector_ivf_build.copy_repo, "delete_namespace", delete_namespace)
    monkeypatch.setattr(
        vector_ivf_build.vector_centroids, "delete_other_generations", delete_other_generations
    )
    rows: dict[tuple[str, str, str], dict[str, Any]] = {}
    if method is not None:
        rows[(ORG, TARGET, methods.MEMORY_SHADOW_METHOD_SLOT)] = {"value": method, "age_ms": age_ms}
    if built:
        rows[(ORG, TARGET, methods.MEMORY_SHADOW_BUILD_SLOT)] = {"value": built, "age_ms": 0}

    async def namespaces(copy: Any, *, after: tuple[str, str]) -> list[tuple[str, str]]:
        return [(ORG, SHADOW)]

    async def read_slots(spec: Any, slots: Sequence[str], **_: Any) -> list[dict[str, Any]]:
        return [{"org": o, "namespace": n, "slot": s, **r} for (o, n, s), r in rows.items()]

    monkeypatch.setattr(vector_ivf_build.copy_repo, "namespaces", namespaces)
    monkeypatch.setattr(vector_ivf_build.index_state, "read_slots", read_slots)
    monkeypatch.setattr(vector_ivf_build.build, "whole_after_ms", lambda: 1_000)
    monkeypatch.setattr(vector_ivf_build.build, "unread_after_ms", lambda: 1_000)

    got, cut = await vector_ivf_build.sweep(
        vector_ivf_build.FACTS, [], bands={}, deadline=time.monotonic() + 60
    )

    assert cut is None and got["swept"] == swept
    expected = [("centroids", TARGET, "memory", DERIVED_SCOPE), ("copy", SHADOW)]
    assert deletes == (expected if swept else [])


@pytest.mark.parametrize("under_way", [False, True])
async def test_a_build_begun_again_keeps_the_slot_it_holds(
    monkeypatch: pytest.MonkeyPatch, under_way: bool
) -> None:
    """With the org's slots taken, a new build waits `queued` behind the setting; one
    under way, begun again for a newer reset, keeps the slot it holds. The state's
    `method` is the target's own row, which says nothing of the shadow's build."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    monkeypatch.setattr(build, "whole_after_ms", lambda: 0)
    written: list[str] = []

    async def write(self: Any, value: str, *stamp: str) -> str:
        written.append(value)
        return value

    async def phases(t: Any) -> str:
        return "advanced"

    monkeypatch.setattr(app._Turn, "write", write)
    monkeypatch.setattr(app, "_phases", phases)
    t = _turn({"reset": 1}, build_value=vi.CLUSTERING if under_way else "")
    t.env.flights = budget.Flights()
    t.env.flights.take(ORG)
    method = {"value": vi.IVF, "age_ms": 0}
    t.slots[(ORG, TARGET, methods.MEMORY_SHADOW_METHOD_SLOT)] = method

    got = await app._begin(t)

    if under_way:
        assert (got, written) == ("advanced", [vi.CLUSTERING])
        assert t.detail["phase"] == vi.PHASE_FILL
    else:
        assert (got, written) == (vi.QUEUED, [vi.QUEUED])
        assert t.detail[vi.LIMIT] == VECTOR_ORG_BUILDS_SETTING


async def test_a_kept_reference_is_read_again_by_key_tuples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept keys bind as tuples, the form an `Array(Tuple(...))` parameter takes; each
    answer row comes back under its set and key."""
    key: store.SetKey = (3, "shared", "bot", "-", "-", "k", 1, "value")
    sent: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            sent.append(dict(params))
            row = dict(zip(("scope_name", "agent", "user_id", "session_id"), key[1:5], strict=True))
            return [
                {
                    **row,
                    "set_id": 3,
                    "memory_key": "k",
                    "version": 1,
                    "leg_name": "value",
                    "v": [1.0],
                }
            ]

    monkeypatch.setattr(store, "_default_client", _CH)

    assert await store.set_recall_vectors(ORG, SHADOW, model=MODEL, keys=[key]) == {key: [1.0]}
    assert sent[0]["keys"] == [key] and isinstance(sent[0]["keys"][0], tuple)
    assert await store.set_recall_vectors(ORG, SHADOW, model=MODEL, keys=[]) == {}


# --- The turns that delete, fail or begin the build again ---

RESET = 5
HOLD_MS = max(build.whole_after_ms(), build.unread_after_ms())


def _named(generation: int, *, age_ms: int = 0) -> dict[str, Any]:
    """The target's `generation/memory/derived` row naming `generation`, none for 0."""
    value = methods.generation_value(generation, "ab") if generation else ""
    return {"value": value, "detail": {}, "age_ms": age_ms}


def _slots(
    *, method: str = vi.IVF, method_age_ms: int = 10**9, named: dict[str, Any] | None = None
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The target's rows a pass read: its derived `method` row and its `generation` row
    (`_named`), naming generation 7 by default."""
    return {
        (ORG, TARGET, methods.MEMORY_SHADOW_METHOD_SLOT): {
            "value": method,
            "age_ms": method_age_ms,
        },
        (ORG, TARGET, methods.MEMORY_SHADOW_GENERATION_SLOT): named or _named(7),
    }


class _Build:
    """What a turn of the shadow's build writes and deletes: each build row it writes
    (value, detail, stamps), each value it writes the `generation` row, the centroids and
    copy rows it deletes, the failures it counts and the builds it begins again; and
    whether the state read now still asks for the build (`asked`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.writes: list[tuple[str, dict[str, Any], tuple[str, ...]]] = []
        self.named: list[str] = []
        self.deleted: list[tuple[Any, ...]] = []
        self.failed: list[tuple[str, str]] = []
        self.begun = 0
        self.asked = True
        self.stored = {7}

        async def write(t: Any, value: str, *stamp: str) -> str:
            self.writes.append((value, json.loads(json.dumps(t.detail)), stamp))
            return value

        async def still_asked(t: Any) -> bool:
            return self.asked

        async def write_slot(spec: Any, org: str, ns: str, slot: str, value: str, **_: Any) -> None:
            assert (ns, slot) == (TARGET, methods.MEMORY_SHADOW_GENERATION_SLOT)
            self.named.append(value)

        async def delete_other_generations(
            org: str, ns: str, cls: str, scope: str, *, generation: int, **_: Any
        ) -> None:
            self.deleted.append(("centroids", ns, cls, scope, generation))

        async def delete_generations_below(
            org: str, ns: str, cls: str, scope: str, *, generation: int, keep: int, **_: Any
        ) -> None:
            self.deleted.append(("below", ns, cls, scope, generation, keep))

        async def has_generation(org: str, ns: str, cls: str, scope: str, g: int, **_: Any) -> bool:
            return g in self.stored

        async def delete_namespace(copy: Any, org: str, namespace: str) -> None:
            self.deleted.append(("copy", copy is store.FACTS, namespace))

        async def begin(t: Any) -> str:
            self.begun += 1
            return "begun"

        patch = monkeypatch.setattr
        patch(app._Turn, "write", write)
        patch(app._Turn, "still_asked", still_asked)
        patch(index_state, "write_slot", write_slot)
        patch(vector_centroids, "delete_other_generations", delete_other_generations)
        patch(vector_centroids, "delete_generations_below", delete_generations_below)
        patch(vector_centroids, "has_generation", has_generation)
        patch(store, "delete_namespace", delete_namespace)
        patch(build, "record_failed", lambda table, reason: self.failed.append((table, reason)))
        patch(app, "_begin", begin)

    async def turn(self, t: Any) -> str:
        return await app.turn(t.env, t.slots, t.state)


@pytest.mark.parametrize(
    ("method_age_ms", "named", "outcome"),
    [
        (10**9, _named(7, age_ms=10**9), "retiring"),  # it names its generation in no row first
        (HOLD_MS - 1, _named(0, age_ms=10**9), "retiring"),  # a writer may still copy
        (10**9, _named(0, age_ms=0), "retiring"),  # a read may still route by the clusters
        (10**9, _named(0, age_ms=10**9), "retired"),
    ],
    ids=["serving", "written", "read", "held"],
)
async def test_a_target_off_ivf_retires_its_shadow_s_copy_once_nothing_takes_it(
    monkeypatch: pytest.MonkeyPatch, method_age_ms: int, named: dict[str, Any], outcome: str
) -> None:
    """A target whose derived method left `ivf` names no generation, then, once every
    write and every read that took the replaced rows has ended, deletes the shadow's copy
    rows and every centroid of the scope `derived`, and empties its build row."""
    world = _Build(monkeypatch)
    slots = _slots(method="exact", method_age_ms=method_age_ms, named=named)
    t = _turn({"reset": RESET, "generation": 7}, build_value=vi.READY, slots=slots, reset=RESET)

    assert await world.turn(t) == outcome

    assert world.named == ([""] if named["value"] else [])
    if outcome == "retired":
        assert world.deleted == [
            ("copy", True, SHADOW),
            ("centroids", TARGET, "memory", DERIVED_SCOPE, 0),
        ]
        assert world.writes == [("", {}, ())]
    else:
        assert world.deleted == [] and world.writes == []


@pytest.mark.parametrize(
    ("row", "purges"),
    [
        ({"purge_age_ms": 10}, True),
        ({"purge_age_ms": 200}, False),  # asked before the build began
        ({"purge_due_age_ms": 10, "purge_due_past_ms": 0}, True),
        ({"purge_due_age_ms": 10, "purge_due_past_ms": -1_000}, False),  # its window is open
    ],
    ids=["purge", "purge-before-start", "window-closed", "window-open"],
)
async def test_a_purge_since_the_build_began_drops_its_clusters_and_begins_it_again(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, int], purges: bool
) -> None:
    """A purge request since the build began, or a windowed one once its window closed:
    the build names no generation, deletes every centroid of the scope, which may hold
    the mean of a purged vector, and begins again; its fill deletes the dead rows."""
    world = _Build(monkeypatch)

    async def phases(t: Any) -> str:
        return "phases"

    monkeypatch.setattr(app, "_phases", phases)
    t = _turn(
        {"reset": RESET, "phase": vi.PHASE_REWRITE},
        slots=_slots(),
        reset=RESET,
        started_at_age_ms=100,
        **row,
    )

    if not purges:
        assert await world.turn(t) == "phases"
        assert world.deleted == [] and world.named == [] and world.begun == 0
        return
    assert await world.turn(t) == "begun"
    assert world.writes[0][0] == vi.CLUSTERING and world.writes[0][2] == (vi.FILL_STARTED_AT,)
    assert world.named == [""]
    assert world.deleted == [("centroids", TARGET, "memory", DERIVED_SCOPE, 0)]
    assert world.begun == 1


async def test_a_settled_build_prunes_only_once_no_read_routes_by_what_it_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _Build(monkeypatch)
    detail = {"reset": RESET, "generation": 7, "prune": 7, domain.SETS: [[1, 10, 11]]}

    def settled(age_ms: int) -> Any:
        return _turn(
            detail,
            build_value=vi.READY,
            slots=_slots(),
            reset=RESET,
            build_age_ms=age_ms,
            audited_at_age_ms=0,
        )

    assert await world.turn(settled(build.unread_after_ms() - 1)) == vi.READY
    assert world.deleted == [] and world.writes == []

    assert await world.turn(settled(build.unread_after_ms())) == vi.READY
    assert world.deleted == [("below", TARGET, "memory", DERIVED_SCOPE, 7, 7)]
    ((value, written, _stamp),) = world.writes
    assert value == vi.READY and "prune" not in written


@pytest.mark.parametrize(
    ("value", "detail", "age_ms", "named", "begins"),
    [
        (vi.FAILED, {"reason": vi.RECALL_CHECK_FAILED}, -1, 0, False),
        (vi.FAILED, {"reason": vi.RECALL_CHECK_FAILED}, 0, 0, True),
        (vi.READY, {}, 0, 0, True),  # its generation is named in no row
        (vi.READY, {"reason": vector_ivf_build.ONE_CLUSTER}, 0, 0, False),
        (vi.READY, {}, 0, 7, False),
    ],
    ids=["failed-recently", "failed-a-day-ago", "ready-unnamed", "one-cluster", "serving"],
)
async def test_a_settled_build_begins_again_after_a_failure_or_once_its_generation_is_unnamed(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    detail: dict[str, Any],
    age_ms: int,
    named: int,
    begins: bool,
) -> None:
    """A failed build begins again `FAILED_RETRY_SECONDS` after its last write; a ready
    one whose `generation` row names none, unless it serves as one cluster."""
    world = _Build(monkeypatch)
    t = _turn(
        {"reset": RESET, **detail},
        build_value=value,
        slots=_slots(named=_named(named)),
        reset=RESET,
        build_age_ms=vector_ivf_build.FAILED_RETRY_SECONDS * 1000 + age_ms,
        audited_at_age_ms=0,
    )

    assert await world.turn(t) == ("begun" if begins else value)
    assert world.begun == int(begins) and world.writes == []


async def test_a_pass_reads_every_due_target_s_unit_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass reads the build units of all its due targets at once, however many
    shadows are set to `ivf`: most are settled builds whose turn writes nothing, such as
    a served shadow younger than its hourly look, and no unit is read alone."""
    targets = [TARGET, "ops"]
    slots = {
        (ORG, ns, slot): {"org": ORG, "namespace": ns, "slot": slot, **row}
        for ns in targets
        for slot, row in (
            (methods.MEMORY_SHADOW_METHOD_SLOT, {"value": vi.IVF, "detail": {}, "age_ms": 10**9}),
            (methods.MEMORY_SHADOW_BUILD_SLOT, {"value": vi.READY, "detail": {}, "age_ms": 0}),
            (methods.MEMORY_SHADOW_GENERATION_SLOT, _named(7)),
        )
    }
    read: list[tuple[Any, list[tuple[str, str]] | None]] = []

    async def read_slots(spec: Any, wanted: list[str], **_: Any) -> list[dict[str, Any]]:
        assert spec is MEMORY_INDEX and wanted == list(app.SLOTS)
        return list(slots.values())

    async def build_states(spec: Any, *, pairs: Any = None, **_: Any) -> list[vi.IndexState]:
        read.append((spec, pairs))
        detail = {"method": vi.IVF, "reset": RESET, "model": MODEL, "generation": 7}
        return [
            vi.index_state(
                {
                    "org": org,
                    "namespace": ns,
                    "build": vi.READY,
                    "build_detail": json.dumps(detail),
                    "reset": RESET,
                    "audited_at_age_ms": 0,
                }
            )
            for org, ns in pairs
        ]

    async def build_state(*_: Any, **__: Any) -> vi.IndexState:
        raise AssertionError("a pass reads no unit alone")

    async def none_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    async def flights() -> budget.Flights:
        return budget.Flights()

    patch = monkeypatch.setattr
    patch(index_state, "read_slots", read_slots)
    patch(index_state, "build_states", build_states)
    patch(index_state, "build_state", build_state)
    patch(org_registry, "takes_work", lambda org, refused: True)
    patch(instances, "read_below", none_below)
    patch(app, "get_client", lambda: None)
    patch(app, "get_embedder", lambda: types.SimpleNamespace(model_name=MODEL, dim=2))
    after = build.AfterPass([], time.monotonic(), [], flights)

    assert await app.run_once(after) == {"shadow_ivf.ready": 2}
    assert read == [(app.UNIT, [(ORG, "ops"), (ORG, TARGET)])]


@pytest.mark.parametrize(
    ("sizes", "stored", "begins"),
    [
        ({1: {10: 60, 11: 60, 0: 10}, 2: {0: 40}}, {7}, False),
        ({1: {10: 60, 11: 60, 0: 10}, 2: {0: 150}}, {7}, True),  # set 2 grew into clusters
        ({1: {10: 60, 11: 60, 0: 200}}, {7}, True),  # set 1's fresh tier outgrew its clusters
        ({1: {10: 60, 11: 60, 0: 10}}, set(), True),  # the store lost the serving generation
    ],
    ids=["looked", "grown", "outgrown", "lost"],
)
async def test_the_hourly_look_begins_again_once_a_set_grows_outgrows_or_is_lost(
    monkeypatch: pytest.MonkeyPatch,
    sizes: dict[int, dict[int, int]],
    stored: set[int],
    begins: bool,
) -> None:
    """Past the audit period a ready build copies what a write left out and deletes the
    dead rows past their share, then begins again once a set not clustered reaches the
    threshold, a clustered set's fresh tier holds more rows than its clusters, or the
    store lost its serving generation; else it writes each clustered set's fresh tier
    counted now, so the next look is an hour on."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 100)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 50)
    world = _Build(monkeypatch)
    world.stored = stored
    walked: list[str] = []

    async def back_fill(t: Any, after: str, *, value: str, reached: Any) -> tuple[str, bool]:
        walked.append("fill")
        return "", True

    async def delete_dead(t: Any, *, fill: bool) -> int:
        walked.append(f"dead fill={fill}")
        return 0

    async def set_sizes(org: str, shadow: str, **_: Any) -> dict[int, dict[int, int]]:
        assert shadow == SHADOW
        return sizes

    monkeypatch.setattr(vector_ivf_build, "back_fill", back_fill)
    monkeypatch.setattr(vector_ivf_build, "delete_dead", delete_dead)
    monkeypatch.setattr(store, "set_sizes", set_sizes)
    t = _turn(
        {"reset": RESET, "generation": 7, domain.SETS: [[1, 10, 11]]},
        build_value=vi.READY,
        slots=_slots(),
        reset=RESET,
        build_age_ms=10**9,
        audited_at_age_ms=vi.AUDIT_SECONDS * 1000,
    )

    outcome = await world.turn(t)

    assert walked == ["fill", "dead fill=False"]
    if begins:
        assert (outcome, world.begun, world.writes) == ("begun", 1, [])
        return
    assert outcome == vi.READY
    ((value, written, stamp),) = world.writes
    assert (value, stamp) == (vi.READY, (vi.AUDITED_AT,))
    assert written[domain.FRESH] == [[1, 10]]


@pytest.mark.parametrize("asked", [True, False])
async def test_an_hourly_look_the_budget_cut_walks_on_from_its_cursor_in_the_next_pass(
    monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    """A look whose walk the pass's budget cut keeps its cursor in the build row, stamps
    no look and deletes nothing yet, so the next pass still finds the look due and walks
    on from that cursor rather than from the first key; once its walk ends it deletes
    the dead rows and runs the checks, here a set grown into clusters. The cursor is a
    key of the shadow's memories: a look that a reset outlived writes nothing back."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 100)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 50)
    world = _Build(monkeypatch)
    world.asked = asked
    walked: list[str] = []
    deletes: list[bool] = []
    ends = iter([("bot/u-1/-/deploy_window", False), ("bot/u-3/-/runbook", True)])

    async def back_fill(t: Any, after: str, *, value: str, reached: Any) -> tuple[str, bool]:
        assert value == vi.READY
        walked.append(after)
        return next(ends)

    async def delete_dead(t: Any, *, fill: bool) -> int:
        deletes.append(fill)
        return 0

    async def set_sizes(org: str, shadow: str, **_: Any) -> dict[int, dict[int, int]]:
        return {1: {10: 60, 11: 60, 0: 10}, 2: {0: 150}}

    monkeypatch.setattr(vector_ivf_build, "back_fill", back_fill)
    monkeypatch.setattr(vector_ivf_build, "delete_dead", delete_dead)
    monkeypatch.setattr(store, "set_sizes", set_sizes)

    def due(detail: dict[str, Any]) -> Any:
        return _turn(
            {"reset": RESET, "generation": 7, domain.SETS: [[1, 10, 11]], **detail},
            build_value=vi.READY,
            slots=_slots(),
            reset=RESET,
            build_age_ms=10**9,
            audited_at_age_ms=vi.AUDIT_SECONDS * 1000,
        )

    got = await world.turn(due({}))

    assert walked == [""] and deletes == []
    if not asked:
        assert (got, world.writes) == ("waiting", [])
        return
    ((value, written, stamp),) = world.writes
    assert got == value == vi.READY and stamp == ()
    assert written[app._CURSOR] == "bot/u-1/-/deploy_window"

    assert await world.turn(due({app._CURSOR: written[app._CURSOR]})) == "begun"
    assert walked == ["", "bot/u-1/-/deploy_window"] and deletes == [False]
    assert world.begun == 1


_KEPT = {"keys": [[1, "shared", "bot", "u-1", "-", "deploy_window", 1, "value"]], "exact": []}


@pytest.mark.parametrize("asked", [True, False])
async def test_a_failed_check_counts_the_failure_and_writes_no_kept_reference(
    monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    """A failed check writes the build failed, its generations to prune, counted under
    the copy. The recall reference, which holds keys of the shadow's memories, is gone
    from the row its stamp writes: an erasure may have deleted the row while the check
    ran, and a reset since then writes nothing more."""
    world = _Build(monkeypatch)
    world.asked = asked
    detail = {"reset": RESET, "phase": vi.PHASE_VERIFY, "generation": 6}
    t = _turn({**detail, app.RECALL_REFERENCE: _KEPT}, build_value=vi.VERIFYING, reset=RESET)

    got = await app._fail(t, vi.RECALL_CHECK_FAILED)

    stamp, *rest = world.writes
    assert stamp[0] == vi.VERIFYING and app.RECALL_REFERENCE not in stamp[1]
    if not asked:
        assert (got, rest, world.failed) == ("waiting", [], [])
        return
    ((value, written, _stamp),) = rest
    assert got == value == vi.FAILED
    assert (written["reason"], written["prune"]) == (vi.RECALL_CHECK_FAILED, 7)
    assert "phase" not in written and app.RECALL_REFERENCE not in written
    assert world.failed == [(vector_ivf_build.FACTS.table_name, vi.RECALL_CHECK_FAILED)]


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize(
    ("phase", "build_value", "key", "kept"),
    [
        (vi.PHASE_FILL, vi.CLUSTERING, app._CURSOR, "bot/u-1/-/deploy_window"),
        (vi.PHASE_VERIFY, vi.VERIFYING, app.RECALL_REFERENCE, _KEPT),
    ],
    ids=["fill", "check"],
)
async def test_a_purge_during_a_fill_or_a_check_writes_no_key_of_a_memory(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    build_value: str,
    key: str,
    kept: Any,
    asked: bool,
) -> None:
    """A purge of a build whose fill or check the pass's budget cut writes neither the
    fill's cursor nor the check's recall reference, keys of the shadow's memories, in its
    stamp: the turn read the state at the start of the pass, so an erasure may have
    deleted the row since, and the build it begins again needs neither."""
    world = _Build(monkeypatch)
    world.asked = asked
    t = _turn(
        {"reset": RESET, "phase": phase, "generation": 6, key: kept},
        build_value=build_value,
        slots=_slots(),
        reset=RESET,
        started_at_age_ms=100,
        purge_age_ms=10,
    )

    assert await world.turn(t) == ("begun" if asked else "waiting")

    ((value, written, stamp),) = world.writes
    assert (value, stamp) == (build_value, (vi.FILL_STARTED_AT,))
    assert key not in written
    assert world.begun == int(asked)


@pytest.mark.parametrize("asked", [True, False])
async def test_a_check_the_budget_cut_keeps_its_reference_only_under_the_build_s_reset(
    monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    """A check cut by the pass's budget keeps its reference in the build row for the next
    pass; one that a reset outlived writes nothing back, so no key of the shadow's
    memories returns to a row an erasure deleted. A passed check serves with none."""
    world = _Build(monkeypatch)
    world.asked = asked
    verdict = {"value": vector_ivf_build.SPENT}

    async def set_sizes(org: str, shadow: str, **_: Any) -> dict[int, dict[int, int]]:
        return {1: {10: 20, 11: 20}}

    async def read_generation(*a: Any, **kw: Any) -> vector_centroids.Generation:
        matrix = _unit([1, 0], [0, 1])
        return vector_centroids.Generation(np.array([10, 11], np.uint32), matrix, {10: 5, 11: 5})

    async def check_recall(t: Any, *a: Any, **kw: Any) -> domain.Recall:
        t.detail[app.RECALL_REFERENCE] = _KEPT
        return domain.Recall(1, 0.97, verdict["value"], 25)

    monkeypatch.setattr(store, "set_sizes", set_sizes)
    monkeypatch.setattr(vector_centroids, "read_generation", read_generation)
    monkeypatch.setattr(app, "check_recall", check_recall)
    detail = {"reset": RESET, "phase": vi.PHASE_VERIFY, "generation": 6, domain.SETS: [[1, 10, 11]]}

    got = await app._verify(_turn(detail, build_value=vi.VERIFYING, reset=RESET))

    if asked:
        ((value, written, _stamp),) = world.writes
        assert got == value == vi.VERIFYING and written[app.RECALL_REFERENCE] == _KEPT
    else:
        assert (got, world.writes) == ("waiting", [])

    world.writes.clear()
    verdict["value"] = vector_ivf_build.PASSED
    got = await app._verify(_turn(detail, build_value=vi.VERIFYING, reset=RESET))
    assert all(app.RECALL_REFERENCE not in written for _v, written, _s in world.writes)
    assert got == (vi.READY if asked else "waiting")
    assert bool(world.named) == asked


@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("copied", [False, True], ids=["copied-none", "copied"])
@pytest.mark.parametrize("ended", [False, True], ids=["walk-cut", "deletes-cut"])
async def test_a_fill_the_budget_cut_keeps_its_cursor_only_under_the_build_s_reset(
    monkeypatch: pytest.MonkeyPatch, ended: bool, copied: bool, asked: bool
) -> None:
    """A fill cut by the pass's budget, in its walk or in the deletes of dead rows after
    it, goes on from the cursor the last pass kept and keeps its own in the build row for
    the next pass. The cursor is a key of the shadow's memories, and an erasure may have
    deleted the row since the pass read it: the stamp of a batch the walk copies writes
    no cursor, the batch's start is kept once that stamp read the reset, and a fill that
    a reset outlived writes nothing more."""
    world = _Build(monkeypatch)
    world.asked = asked
    deletes: list[bool] = []
    walked: list[str] = []

    async def back_fill(t: Any, after: str, *, value: str, reached: Any) -> tuple[str, bool]:
        walked.append(after)
        if copied:
            if not await t.stamp_start(value):
                raise vector_ivf_build.Stopped
            await reached(after)
        return "bot/u-1/-/deploy_window", ended

    async def delete_dead(t: Any, *, fill: bool) -> int:
        deletes.append(fill)
        t.env.spent = lambda: True
        return 0

    monkeypatch.setattr(vector_ivf_build, "back_fill", back_fill)
    monkeypatch.setattr(vector_ivf_build, "delete_dead", delete_dead)

    got = await app._fill(
        _turn({"reset": RESET, app._CURSOR: "bot/u-1/-/build_notes"}, reset=RESET)
    )

    assert walked == ["bot/u-1/-/build_notes"]
    assert deletes == ([True] if ended and (asked or not copied) else [])
    stamps = [written for _v, written, stamp in world.writes if stamp]
    assert len(stamps) == int(copied) and all(app._CURSOR not in w for w in stamps)
    kept = [(value, written) for value, written, stamp in world.writes if not stamp]
    if asked:
        *batches, (value, written) = kept
        assert got == value == vi.CLUSTERING
        assert written[app._CURSOR] == "bot/u-1/-/deploy_window"
        starts = [w[app._CURSOR] for _v, w in batches]
        assert starts == (["bot/u-1/-/build_notes"] if copied else [])
    else:
        assert (got, kept) == ("waiting", [])


@pytest.mark.parametrize("asked", [True, False])
async def test_a_fill_that_ends_past_a_copied_batch_leaves_the_next_pass_its_start(
    monkeypatch: pytest.MonkeyPatch, asked: bool
) -> None:
    """A pass that ends inside the walk, by a failure or a restart, leaves the build row
    the start of the last batch it copied: the walk hands that start to the turn once the
    batch's stamp read the reset, before the batch copies, and the turn writes it. A
    batch with nothing to copy stamps nothing and keeps nothing, and one whose stamp
    found the reset moved keeps nothing either."""
    world = _Build(monkeypatch)
    world.asked = asked
    ranges = iter(
        [
            ("bot/u-1/-/deploy_window", False),
            ("bot/u-2/-/notes", False),
            ("bot/u-3/-/runbook", True),
        ]
    )
    fills: list[tuple[str, int]] = []

    async def batch_end(copy: Any, org: str, shadow: str, **_: Any) -> tuple[str, bool]:
        assert shadow == SHADOW
        return next(ranges)

    async def missing(copy: Any, org: str, shadow: str, *, after: str, **_: Any) -> int:
        return 0 if after == "bot/u-1/-/deploy_window" else 5

    async def fill(copy: Any, org: str, shadow: str, *, after: str, **_: Any) -> None:
        fills.append((after, len(world.writes)))
        if after == "bot/u-2/-/notes":
            raise ConnectionError("reset by peer")

    monkeypatch.setattr(store, "batch_end", batch_end)
    monkeypatch.setattr(store, "missing", missing)
    monkeypatch.setattr(store, "fill", fill)
    t = _turn({"reset": RESET, app._CURSOR: "bot/u-1/-/build_notes"}, reset=RESET)

    if not asked:
        assert await app._fill(t) == "waiting"
        ((_value, written, stamp),) = world.writes
        assert stamp == (vi.FILL_STARTED_AT,) and app._CURSOR not in written
        assert fills == []
        return
    with pytest.raises(ConnectionError):
        await app._fill(t)

    # Each copied batch: its stamp, with no cursor, then its start, then its copy.
    assert fills == [("bot/u-1/-/build_notes", 2), ("bot/u-2/-/notes", 4)]
    assert [(stamp, written.get(app._CURSOR)) for _v, written, stamp in world.writes] == [
        ((vi.FILL_STARTED_AT,), None),
        ((), "bot/u-1/-/build_notes"),
        ((vi.FILL_STARTED_AT,), None),
        ((), "bot/u-2/-/notes"),
    ]

"""The `ivf` build of a document namespace (`server/knowledge/app/vector_ivf_build.py`),
turn by turn over a fake copy, centroid table and state rows.

A defect these fail on: a phase run out of order, a build that takes a slot no slot is
free for or takes a second one for a newer reset, a `generation` row written before its
recall check, a generation served with a centroid that is not the mean of rows its id
holds, a training, a rewrite or a serve beside an erasure's re-centre or a split, a
build that goes on by a generation an erasure deleted, a generation deleted while a read may still route by it, a check that
fails before raising the multiplier and then the probes, a check cut by the pass's
budget that scans again what it scanned, a failure left uncounted, never retried or
retried on the sample it failed on, a rewrite that queues its deletes without bound,
sends one for each batch, moves its cursor past rows whose delete it has not sent,
inserts again a row a stopped turn moved, or sleeps on them, a build that waits on them
for good, a check begun before they are applied, that reads fewer candidates than a
search or that widens probes covering every cluster, a small namespace clustered, a
retrain that moves an id, drops what capped the clusters, fails on clusters left with
no row or, failed after a reset that erased no row, stops serving the generation before
it, a user erasure that leaves a stored centroid equal to an erased chunk's vector while
its retrain fails, a training past the pass's deadline or deaf to the pass's stop, a
turn taken with every index turned off or beside a process below
the centroids' migration, a batch, a training or a serve that writes copy rows,
centroids or state rows after an erasure's reset, a rewrite or a prune that deletes
outside the build's journal path, a graph namespace's clusters build that writes the
graph build's `build` row, runs for a small graph or goes on once the method is another,
a memory index that reads `clusters` rows, which it never holds, and a first clusters
build that does not keep the graph serving when it served then, keeps a graph that did
not, or loses the mark at a later reset or retraining.
"""

from __future__ import annotations

import dataclasses
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import ch_params, governance_journal, instances, org_registry
from server.core.governance_journal import GovernanceBypass
from server.core.vectors.index import budget, build, ivf, methods, vector_centroids
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexState
from server.erasure.app import saga_steps
from server.erasure.store import steps_memory
from server.knowledge.app import vector_ivf_build as ivf_build
from server.knowledge.app import vector_ivf_maintenance
from server.knowledge.domain import vector_copy
from server.knowledge.store import vector_copy as copy_repo
from server.settings import settings
from server.workers import pass_context

ORG, NS, MODEL, DIM = "acme", "docs", "m1", 8
BLOBS, PER_BLOB = 4, 100
GEN, COPY, TABLE = methods.GENERATION_SLOT, methods.COPY_SLOT, methods.TABLE_SLOT
SPLITTING = methods.MAINTENANCE_SLOT


def _vectors() -> dict[str, np.ndarray]:
    """Four tight blobs, one address each row."""
    rng = np.random.default_rng(7)
    out = {}
    for b in range(BLOBS):
        centre = np.zeros(DIM, dtype=np.float32)
        centre[b] = 1.0
        for i in range(PER_BLOB):
            out[f"doc://{b}/{i:03d}"] = centre + rng.normal(0, 0.05, DIM).astype(np.float32)
    return out


def _chunk(uri: str, vector: np.ndarray) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "embedding_model": MODEL,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "hidden": 0,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "embed_input_sha256": "",
        "embedding": [float(x) for x in vector],
        "embedding_dim": DIM,
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
    }


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    return 1.0 - float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))


class _World:
    """One namespace: its chunks, its copy rows, its centroid generations and its state
    rows, with every statement the build sends recorded."""

    def __init__(self, vectors: dict[str, np.ndarray]) -> None:
        self.chunks = vectors
        # The chunk writes put each chunk's copy row in the fresh tier beside it.
        self.copy: dict[tuple[int, int, str, int, int], dict[str, Any]] = {
            self._keyed(r): dict(r)
            for r in vector_copy.copy_rows([_chunk(u, v) for u, v in vectors.items()])
        }
        self.gens: dict[int, vector_centroids.Generation] = {}
        self.build: dict[str, Any] = {"value": "", "detail": {}, "age_ms": 0}
        self.slots: dict[str, dict[str, Any]] = {}
        self.slot_reads: list[tuple[list[str], Any]] = []  # (slots, pairs) of each read
        self.reset = 5
        self.writes: list[tuple[str, str, dict[str, Any]]] = []  # (slot, value, detail)
        self.candidate_reads: list[tuple[int, int]] = []  # (multiplier, probed clusters)
        self.candidate_counts: set[int] = set()
        self.good_from = (0, 0)  # (multiplier, probed clusters) a read is exact from
        self.deleted_below: list[int] = []
        self.inserted = 0
        self.reset_at_phase = ""  # an erasure's reset lands once the build writes this phase
        self.exact_scans: list[tuple[str, int, int]] = []
        self.deletes: list[int] = []  # the keys of each delete of rewritten rows
        self.deleted_to: list[list[Any]] = []  # the last key of each delete
        self.batch_reads: list[int] = []  # the unapplied deletes when each batch was read
        self.fill_stamps = 0  # the build writes that stamped a batch's start
        self.stamps_at_sample: list[int] = []
        self.reset_at_sample = False  # an erasure's reset lands while the training samples
        # The deletes of rewritten rows ClickHouse has not applied; it applies one each
        # `apply_every` reads of them.
        self.unapplied = 0
        self.apply_every = 1
        self.unapplied_reads = 0
        self.unapplied_seen: list[int] = []
        self.unapplied_at_delete: list[int] = []
        self.unapplied_at_exact: list[int] = []
        self.sample_seeds: list[int] = []  # the seed of each training sample and recall sample
        self.lease_held = False  # another holder keeps the namespace's clusters lease
        self.split_at_phase = ""  # a split begins once the build writes this phase

    # --- the state rows ---

    def state(self, **over: Any) -> IndexState:
        b = self.build
        return IndexState(
            org=ORG,
            namespace=NS,
            method=vi.IVF,
            method_age_ms=0,
            reset=self.reset,
            reset_pending=False,
            build=b["value"],
            build_age_ms=b["age_ms"],
            detail=dict(b["detail"]),
            ages_ms={},
        )._replace(**over)

    def env(self, **over: Any) -> ivf_build.Pass:
        slots = {
            (ORG, NS, s): {"value": r["value"], "detail": dict(r["detail"])}
            for s, r in self.slots.items()
        }
        fields: dict[str, Any] = {"bands": set(), "flights": budget.Flights()}
        return ivf_build.Pass(model=MODEL, dim=DIM, slots=slots, **(fields | over))

    async def write_build(
        self, spec, org, namespace, value, *, detail, keep=(), stamp=(), actor, ch=None
    ):
        self.build = {"value": value, "detail": json.loads(detail), "age_ms": 0}
        self.writes.append(("build", value, json.loads(detail)))
        self.fill_stamps += vi.FILL_STARTED_AT in stamp
        if self.reset_at_phase and self.build["detail"].get("phase") == self.reset_at_phase:
            self.reset += 1
            self.reset_at_phase = ""
        if self.split_at_phase and self.build["detail"].get("phase") == self.split_at_phase:
            self.slots[SPLITTING] = {"value": vector_ivf_maintenance.SPLIT, "detail": {}}
            self.split_at_phase = ""

    async def build_state(self, spec, org, namespace, scope="", *, ch=None):
        return self.state()

    async def read_slots(self, spec, slots, *, org=None, namespace=None, pairs=None, ch=None):
        self.slot_reads.append((list(slots), pairs))
        if pairs is not None and (ORG, NS) not in pairs:
            return []
        return [
            {"org": ORG, "namespace": NS, "slot": s, **self.slots[s], "age_ms": 0}
            for s in slots
            if s in self.slots
        ]

    async def write_slot(
        self, spec, org, namespace, slot, value, *, detail, keep=(), stamp=(), actor, ch=None
    ):
        self.slots[slot] = {"value": value, "detail": json.loads(detail)}
        self.writes.append((slot, value, json.loads(detail)))

    # --- the centroids ---

    async def write_generation(
        self, org, namespace, cls, scope, *, model, generation, ids, matrix, rows, seed, ch=None
    ):
        ids = np.asarray(ids, dtype=np.uint32)
        self.gens[generation] = vector_centroids.Generation(
            ids=ids,
            matrix=np.asarray(matrix, dtype=np.float32),
            rows=dict(zip(map(int, ids), rows, strict=True)),
        )

    async def read_generation(self, org, namespace, cls, scope, *, model, generation, ch=None):
        return self.gens.get(generation)

    async def latest_generation(self, org, namespace, cls, scope, *, ch=None):
        return max(self.gens, default=0)

    async def has_generation(self, org, namespace, cls, scope, generation, *, ch=None):
        return generation in self.gens

    async def delete_generations_below(
        self, org, namespace, cls, scope, *, generation, keep=0, ch=None
    ):
        self.deleted_below.append(generation)
        self.gens = {g: v for g, v in self.gens.items() if g >= generation or g == keep}

    async def delete_document_centroids(self, org, namespaces, *, ch=None):
        held = sum(len(g.ids) for g in self.gens.values()) if NS in namespaces else 0
        if held:
            self.gens = {}
        return held

    # --- the copy ---

    def _keyed(self, row: dict[str, Any]) -> tuple[int, int, str, int, int]:
        return (row["set_id"], row["cid"], row["source_uri"], row["chunk_idx"], row["doc_version"])

    def held(self) -> set[str]:
        return {k[2] for k in self.copy}

    async def chunk_rows(self, org, namespace, *, model, ch=None):
        return len(self.chunks)

    async def fill_copy(self, uris: Collection[str]) -> None:
        """The copy rows the chunk writes of `uris` insert beside their chunk rows."""
        held = self.held()
        found = [_chunk(u, self.chunks[u]) for u in uris if u not in held]
        await self.insert_copy_rows(vector_copy.copy_rows(found))

    async def insert_copy_rows(self, rows, *, ch=None):
        self.inserted += len(rows)
        for r in rows:
            self.copy[self._keyed(r)] = dict(r)

    async def cluster_sizes(self, org, namespace, *, model, ch=None):
        return dict(Counter(k[1] for k in self.copy))

    async def sample_vectors(self, org, namespace, *, model, dim, rows, of, seed, ch=None):
        self.sample_seeds.append(seed)
        self.stamps_at_sample.append(self.fill_stamps)
        if self.reset_at_sample:
            self.reset += 1
        found = [(r["cid"], r["embedding"]) for r in self.copy.values()]
        # `rows` in `of` by a hash of each row's place
        found = [f for i, f in enumerate(found) if (i * 2_654_435_761 + seed) % max(of, 1) < rows][
            :rows
        ]
        return np.asarray([v for _, v in found], dtype=np.float16), np.asarray(
            [c for c, _ in found], dtype=np.uint32
        )

    async def sample_clusters(self, org, namespace, *, model, dim, ids, per, seed, ch=None):
        taken: Counter[int] = Counter()
        found = []
        for r in self.copy.values():
            if ids[0] <= r["cid"] <= ids[1] and taken[r["cid"]] < per:
                taken[r["cid"]] += 1
                found.append((r["cid"], r["embedding"]))
        # an empty answer as the store's reader gives none: no row, no width
        return np.asarray([v for _, v in found], dtype=np.float16), np.asarray(
            [c for c, _ in found], dtype=np.uint32
        )

    async def rewrite_rows(self, org, namespace, *, model, ids, after, rows, ch=None):
        self.batch_reads.append(self.unapplied)
        lo, hi = ids
        keyed = sorted(k for k in self.copy if not lo <= k[1] <= hi)
        return [dict(self.copy[k]) for k in keyed if k > tuple(after)][:rows]

    async def rewritten_keys(self, org, namespace, *, model, ids, keys, ch=None):
        lo, hi = ids
        held = {(k[0], k[2], k[3], k[4]) for k in self.copy if lo <= k[1] <= hi}
        return {k for k in keys if (k[0], k[2], k[3], k[4]) in held}

    async def delete_rewritten(self, org, namespace, *, model, keys, wait=False, ch=None):
        self.deletes.append(len(keys))
        self.deleted_to.append(list(keys[-1]))
        self.unapplied_at_delete.append(self.unapplied)
        self.unapplied += 1
        for k in keys:
            self.copy.pop(tuple(k), None)

    async def rewrites_unapplied(self, org, namespace, *, ch=None):
        held = self.unapplied
        self.unapplied_seen.append(held)
        self.unapplied_reads += 1
        if held and self.unapplied_reads % self.apply_every == 0:
            self.unapplied -= 1
        return held

    async def held_keys(self, org, namespace, *, model, keys, ch=None):
        return {tuple(k) for k in keys if tuple(k) in self.copy}

    def _live(self) -> dict[tuple[str, int, int], np.ndarray]:
        return {
            (k[2], k[3], k[4]): np.asarray(r["embedding"], dtype=np.float32)
            for k, r in self.copy.items()
        }

    async def recall_sample(self, org, namespace, *, model, vectors, of, seed, ch=None):
        self.sample_seeds.append(seed)
        return [(key, list(map(float, v))) for key, v in sorted(self._live().items())[:vectors]]

    async def recall_vectors(self, org, namespace, *, model, keys, ch=None):
        live = self._live()
        return {key: list(map(float, live[key])) for key in keys if key in live}

    async def exact_copy_neighbours(self, org, namespace, *, model, of, vector, count, ch=None):
        self.exact_scans.append(of)
        self.unapplied_at_exact.append(self.unapplied)
        q = np.asarray(vector, dtype=np.float32)
        near = sorted((_cosine(q, v), key) for key, v in self._live().items() if key != of)
        return {key: d for d, key in near[:count]}

    async def candidates(
        self, org, namespaces, *, model, vector, count, seconds, cids, multiplier, ch=None
    ):
        probed = len(cids) - 1
        self.candidate_reads.append((multiplier, probed))
        self.candidate_counts.add(count)
        q = np.asarray(vector, dtype=np.float32)
        rows = [
            (k[2], k[3], k[4], np.asarray(r["embedding"], dtype=np.float32))
            for k, r in self.copy.items()
            if k[1] in cids
        ]
        near = sorted((_cosine(q, v), u, i, d) for u, i, d, v in rows)
        if (multiplier, probed) < self.good_from or multiplier < self.good_from[0]:
            near = near[:3]  # codes too coarse: most neighbours missed
        return [
            {"source_uri": u, "chunk_idx": i, "doc_version": d, "distance": dist}
            for dist, u, i, d in near[:count]
        ]

    def written(self, slot: str) -> list[tuple[str, dict[str, Any]]]:
        return [(v, d) for s, v, d in self.writes if s == slot]

    def generations_named(self) -> list[int]:
        return [methods.generation_of(v) for v, _ in self.written(GEN)]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch):
    def _install(vectors: dict[str, np.ndarray] | None = None) -> _World:
        w = _World(_vectors() if vectors is None else vectors)
        for name in ("write_build", "build_state", "read_slots", "write_slot"):
            monkeypatch.setattr(index_state, name, getattr(w, name))
        for name in (
            "write_generation",
            "read_generation",
            "latest_generation",
            "has_generation",
            "delete_generations_below",
        ):
            monkeypatch.setattr(vector_centroids, name, getattr(w, name))
        monkeypatch.setattr(steps_memory, "delete_document_centroids", w.delete_document_centroids)

        @asynccontextmanager
        async def clusters_lease(org: str, namespace: str, *, wait_s: float = 0.0):
            yield not w.lease_held

        monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", clusters_lease)
        for name in (
            "chunk_rows",
            "insert_copy_rows",
            "cluster_sizes",
            "sample_vectors",
            "sample_clusters",
            "rewrite_rows",
            "rewritten_keys",
            "delete_rewritten",
            "rewrites_unapplied",
            "held_keys",
            "recall_sample",
            "recall_vectors",
            "exact_copy_neighbours",
            "candidates",
        ):
            monkeypatch.setattr(copy_repo, name, getattr(w, name))

        async def allocate_band(table: str, *, held: Any, ch: Any = None) -> tuple[int, str | None]:
            return 72, None

        monkeypatch.setattr(budget, "allocate_band", allocate_band)
        # Two of the four clusters stay within it as their rows are estimated at
        # training (each within a tenth of PER_BLOB), and three never do.
        monkeypatch.setattr(settings, "vector_method_threshold_documents", 250)
        monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 100)
        return w

    return _install


@pytest.fixture
def failed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The reasons of the failures the builds counted, each under the copy's table,
    which the alert names: the graph's table would read as an `hnsw` build's."""
    out: list[str] = []

    def record(table: str, reason: str) -> None:
        assert table == "chunk_ivf"
        out.append(reason)

    monkeypatch.setattr(build, "record_failed", record)
    return out


def _after(states: list[IndexState]) -> build.AfterPass:
    """What the `hnsw` pass hands the `ivf` builds: no org refused, no build in flight."""
    flights = budget.Flights()

    async def held() -> budget.Flights:
        return flights

    return build.AfterPass(states, 0.0, [], held)


async def _turns(w: _World, most: int = 10) -> list[str]:
    """Turns until the build settles; what each left."""
    out = []
    for _ in range(most):
        out.append(await ivf_build.turn(w.state(), w.env()))
        if out[-1] in (vi.READY, vi.FAILED):
            break
    return out


def _phases(w: _World) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    for value, detail in w.written("build"):
        step = (value, str(detail.get("phase") or detail.get("reason") or ""))
        if not seen or seen[-1] != step:
            seen.append(step)
    return seen


async def test_a_large_namespace_trains_rewrites_checks_and_then_serves(world: Any) -> None:
    # the writers stored every row before any centroids, in the fresh tier
    w = world()

    # the check waits a turn for ClickHouse to apply the rewrite's delete
    assert await _turns(w) == [vi.VERIFYING, vi.READY]

    assert _phases(w) == [
        (vi.CLUSTERING, vi.PHASE_TRAIN),
        (vi.CLUSTERING, vi.PHASE_FILL),
        (vi.CLUSTERING, vi.PHASE_REWRITE),
        (vi.VERIFYING, vi.PHASE_VERIFY),
        (vi.READY, ""),
    ]
    [waited] = [d for _, d in w.written("build") if ivf_build.WAITING in d]
    assert waited[ivf_build.WAITING] == 1 and ivf_build.WAITING not in w.build["detail"]
    # the first generation is numbered above the fresh tier, one id a blob; once every
    # row has its cluster, the one checked and served keeps the ids, each centroid at
    # the mean of the rows its id holds, with their count
    assert list(w.gens) == [1, 2]
    assert w.gens[1].ids.tolist() == w.gens[2].ids.tolist() == [1, 2, 3, 4]
    # each cluster's rows, estimated from the sample, then counted
    assert all(abs(n - PER_BLOB) <= PER_BLOB // 10 for n in w.gens[1].rows.values())
    assert w.gens[2].rows == dict.fromkeys([1, 2, 3, 4], PER_BLOB)
    # every row is in its cluster and the namespace's band, once
    assert len(w.copy) == BLOBS * PER_BLOB
    assert {(k[1], r["band"]) for k, r in w.copy.items()} <= {(c, 72) for c in (1, 2, 3, 4)}
    by_blob = {(k[2].split("/")[2], k[1]) for k in w.copy}
    assert len(by_blob) == BLOBS
    assert w.written(TABLE) == [(copy_repo.COPY_TABLE, {"band": 72, "band_held_by": ""})]
    # the generation is named once, after its check, under a token of the serve
    [(value, detail)] = w.written(GEN)
    assert methods.generation_of(value) == 2 and value.startswith("2:")
    names_at = next(i for i, (s, *_) in enumerate(w.writes) if s == GEN)
    checked_at = max(i for i, (s, v, _) in enumerate(w.writes) if v == vi.VERIFYING)
    assert checked_at < names_at
    assert detail["recall"] >= vi.RECALL_FLOOR_METHOD
    assert (detail["clusters"], detail["band"], detail["fresh_rows"]) == (4, 72, 0)
    # the check reads as many candidates as a search of the default page
    assert w.candidate_counts == {vi.CANDIDATE_COUNT}
    assert w.build["detail"]["prune"] == 2
    # the copy's own row is the count's, which no build writes
    assert COPY not in w.slots


async def test_the_generation_served_has_each_centroid_at_the_mean_of_its_rows(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A training whose centroid of blob 0 leans toward blob 1 still puts blob 0's rows
    under its id: the generation checked and served moves it to their mean, so a
    centroid holds only vectors its id holds, which an erasure's re-centre relies on."""
    w = world()
    trained = ivf.train
    leaning = np.zeros(DIM, dtype=np.float32)
    leaning[:2] = (1.0, 0.6)

    def train(sample: np.ndarray, k: int, **kw: Any) -> ivf.Trained:
        out = trained(sample, k, **kw)
        at = int(np.argmax(out.centroids[:, 0]))
        out.centroids[at] = ivf.unit_rows(leaning[None])[0]
        return out

    monkeypatch.setattr(ivf, "train", train)
    monkeypatch.setattr(ivf, "SAMPLE_PER_CLUSTER", PER_BLOB)

    assert (await _turns(w))[-1] == vi.READY

    [(value, detail)] = w.written(GEN)
    # the `generation` row names it a generation of the means of its rows
    g = methods.generation_of(value)
    assert detail[vector_ivf_maintenance.OF_MEMBERS] == g
    served = w.gens[g]
    for at, cid in enumerate(served.ids.tolist()):
        held = [np.asarray(r["embedding"]) for k, r in w.copy.items() if k[1] == cid]
        mean = ivf.unit_rows(np.mean(ivf.unit_rows(np.stack(held)), axis=0)[None])[0]
        assert np.allclose(served.matrix[at], mean, atol=5e-3), cid
    # the training's leaning centroid was the one its rows were assigned by
    assert any(np.allclose(m, ivf.unit_rows(leaning[None])[0]) for m in w.gens[1].matrix)


async def test_a_build_waits_queued_while_the_slots_are_taken(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    taken = budget.Flights()
    taken.take("globex")

    assert await ivf_build.turn(w.state(), w.env(flights=taken)) == vi.QUEUED
    assert w.build["detail"] == {"method": vi.IVF, vi.LIMIT: "vector_index_builds_in_flight"}
    writes = len(w.writes)
    assert await ivf_build.turn(w.state(), w.env(flights=taken)) == vi.QUEUED
    assert len(w.writes) == writes
    assert w.gens == {} and w.inserted == 0

    assert await ivf_build.turn(w.state(), w.env()) == vi.VERIFYING


async def test_a_check_below_the_floor_raises_the_multiplier_then_the_probes(
    world: Any, monkeypatch: pytest.MonkeyPatch, failed: list[str]
) -> None:
    w = world()
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 25)
    w.good_from = (100, 2)

    assert (await _turns(w))[-1] == vi.READY

    steps = list(dict.fromkeys(w.candidate_reads))
    assert steps == [(25, 1), (50, 1), (100, 1), (100, 2)]
    [(_, detail)] = w.written(GEN)
    assert (detail["probes"], detail["codes_multiplier"]) == (2, 100)
    assert failed == []


async def test_a_check_that_cannot_reach_the_floor_fails_and_is_counted(
    world: Any, monkeypatch: pytest.MonkeyPatch, failed: list[str]
) -> None:
    w = world()
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(settings, "vector_ivf_codes_multiplier", 25)
    w.good_from = (1_000, 99)  # never

    assert (await _turns(w))[-1] == vi.FAILED

    # twice two probes would pass the scan threshold the clamp cuts at
    assert list(dict.fromkeys(w.candidate_reads)) == [(25, 1), (50, 1), (100, 1), (100, 2)]
    assert w.build["detail"]["reason"] == vi.RECALL_CHECK_FAILED
    assert w.build["detail"]["prune"] == 3
    assert w.written(GEN) == []
    assert failed == [vi.RECALL_CHECK_FAILED]
    # a failed build stays failed, and deletes its generation once no read routes by it
    assert await ivf_build.turn(w.state(build_age_ms=0), w.env()) == vi.FAILED
    assert w.gens and w.deleted_below == []
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.FAILED
    assert w.deleted_below == [3] and w.gens == {}
    assert "prune" not in w.build["detail"]


async def test_the_generations_below_are_deleted_once_no_read_routes_by_them(world: Any) -> None:
    w = world()
    assert (await _turns(w))[-1] == vi.READY
    w.gens[0] = w.gens[2]  # one before it, beside the one trained

    assert (
        await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms() - 1), w.env()) == vi.READY
    )
    assert w.deleted_below == []
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.READY
    assert w.deleted_below == [2] and list(w.gens) == [2]


async def test_the_rewrite_and_the_prune_delete_inside_the_builds_journal_path(
    world: Any, monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None]
) -> None:
    """The rewrite's delete of the rows it moved and the prune of the generations below
    the serving one send their statements while the guard refuses a delete from a content
    table outside a journal path that holds it. Fails when either runs outside the build's
    path: the turn raises, and a server counts a governance bypass."""
    w = world()

    def guarded(sql: str, send: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def sent(*args: Any, **kw: Any) -> Any:
            governance_journal.observe_statement(sql)  # as `CHClient.execute` does
            return await send(*args, **kw)

        return sent

    monkeypatch.setattr(
        copy_repo, "delete_rewritten", guarded(copy_repo.DELETE_REWRITTEN, w.delete_rewritten)
    )
    monkeypatch.setattr(
        vector_centroids,
        "delete_generations_below",
        guarded(vector_centroids.DELETE_GENERATIONS_BELOW, w.delete_generations_below),
    )
    # rows stored in the fresh tier before any centroids: the rewrite moves them
    half = sorted(w.chunks)[::2]
    await w.insert_copy_rows(vector_copy.copy_rows([_chunk(u, w.chunks[u]) for u in half]))

    assert (await _turns(w))[-1] == vi.READY
    w.gens[0] = w.gens[2]  # one before it, beside the one trained
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.READY

    assert w.deletes and w.deleted_below == [2]
    assert governance_journal.bypasses() == []
    # Outside the build the guard refuses the same statements.
    with pytest.raises(GovernanceBypass, match="loom.chunk_ivf"):
        await copy_repo.delete_rewritten(ORG, NS, model=MODEL, keys=[])
    with pytest.raises(GovernanceBypass, match="loom.vector_centroids"):
        await vector_centroids.delete_generations_below(ORG, NS, "documents", "", generation=1)


async def test_a_namespace_below_the_threshold_is_ready_as_one_cluster(world: Any) -> None:
    w = world({u: v for u, v in list(_vectors().items())[:150]})

    assert await _turns(w) == [vi.READY]

    assert w.build["detail"]["reason"] == ivf_build.ONE_CLUSTER
    assert w.gens == {} and w.written(GEN) == [] and w.written(TABLE) == []
    assert {k[1] for k in w.copy} == {0} and len(w.copy) == 150
    assert w.candidate_reads == []

    # an hourly look begins the build once it has grown past the threshold
    aged = vi.AUDIT_SECONDS * 1000
    assert await ivf_build.turn(w.state(build_age_ms=aged - 1), w.env()) == vi.READY
    w.chunks = _vectors()
    await w.fill_copy(w.chunks)
    # its copy holds every row, so it trains and rewrites its rows in one turn, and serves
    # in the next, once ClickHouse applied the rewrite's delete
    assert await ivf_build.turn(w.state(build_age_ms=aged), w.env()) == vi.VERIFYING
    assert await ivf_build.turn(w.state(), w.env()) == vi.READY
    assert w.generations_named() == [2]
    assert {k[1] for k in w.copy} == {1, 2, 3, 4}


async def test_a_batch_after_an_erasure_reset_writes_no_copy_row(world: Any) -> None:
    w = world()
    state = w.state()
    w.reset += 1  # an erasure's reset, after the pass read the state

    held = dict(w.copy)
    assert await ivf_build.turn(state, w.env()) == "waiting"
    assert w.inserted == 0 and w.copy == held and w.gens == {}
    # the training stamped its start, where the erasure waits it out, and sampled nothing
    assert w.build["value"] == vi.CLUSTERING and w.fill_stamps == 1
    assert w.stamps_at_sample == []

    # a reset whose drop is pending takes no turn at all
    writes = len(w.writes)
    assert await ivf_build.turn(w.state(reset_pending=True), w.env()) == "waiting"
    assert len(w.writes) == writes


async def test_an_erasure_reset_during_the_training_leaves_no_centroid_or_state_row(
    world: Any,
) -> None:
    """The training stamps its start before its sample, so an erasure waits it out, and
    reads the state again before its first write: a reset that lands while it samples
    and trains drops what it trained, and writes no centroid, band or generation row."""
    w = world()
    w.reset_at_sample = True

    assert await ivf_build.turn(w.state(), w.env()) == "waiting"

    assert w.stamps_at_sample == [1]  # stamped before the sample was read
    assert w.gens == {} and w.written(TABLE) == [] and w.written(GEN) == []
    assert w.inserted == 0 and w.build["detail"]["phase"] == vi.PHASE_TRAIN


async def test_a_rewrite_after_an_erasure_reset_moves_no_row(world: Any) -> None:
    w = world()
    held, inserted = dict(w.copy), w.inserted
    w.reset_at_phase = vi.PHASE_REWRITE

    assert await ivf_build.turn(w.state(), w.env()) == "waiting"

    assert list(w.gens) == [1]
    assert w.copy == held and w.inserted == inserted
    assert w.written(GEN) == []


async def test_a_rewrite_batch_whose_clusters_come_past_the_insert_limit_moves_no_row(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch's clusters are found before its insert limit is checked: a batch that
    began inside the limit and found them after inserts nothing, so no batch commits
    after the fill limit an erasure waits out."""
    w = world()
    assign_rows = ivf.assign_rows

    def slow(rows: Any, cents: Any) -> Any:
        time.sleep(0.05)
        return assign_rows(rows, cents)

    monkeypatch.setattr(ivf, "assign_rows", slow)
    monkeypatch.setattr(ivf_build, "INSERT_BY_SECONDS", 0.01)
    held, inserted = dict(w.copy), w.inserted

    assert await ivf_build.turn(w.state(), w.env()) == vi.CLUSTERING

    assert w.build["detail"]["phase"] == vi.PHASE_REWRITE
    assert w.copy == held and w.inserted == inserted


async def test_a_rewrite_and_its_check_wait_while_a_split_is_under_way(world: Any) -> None:
    """A split begun once the build trained: no rewrite batch moves a row while it is
    under way, since the build would move the split's copies back, and the build serves
    only once it has ended."""
    w = world()
    held = dict(w.copy)
    w.split_at_phase = vi.PHASE_REWRITE

    assert await ivf_build.turn(w.state(), w.env()) == vi.CLUSTERING
    assert list(w.gens) == [1] and w.copy == held
    assert w.build["detail"]["phase"] == vi.PHASE_REWRITE

    del w.slots[SPLITTING]
    w.split_at_phase = vi.PHASE_VERIFY
    assert (await _turns(w))[-1] == vi.VERIFYING
    assert w.build["detail"]["phase"] == vi.PHASE_VERIFY and w.written(GEN) == []

    del w.slots[SPLITTING]
    assert (await _turns(w))[-1] == vi.READY
    assert w.generations_named() == [2]


async def test_a_build_trains_only_while_it_holds_the_clusters_lease(world: Any) -> None:
    """An erasure's re-centre or a split holds the lease: a training beside it would
    sample rows it is deleting or moving."""
    w = world()
    w.lease_held = True

    assert await ivf_build.turn(w.state(), w.env()) == vi.CLUSTERING
    assert w.gens == {} and w.inserted == 0
    assert w.build["detail"]["phase"] == vi.PHASE_TRAIN

    # a split under way keeps the build waiting too, though the lease is free
    w.lease_held = False
    w.slots[SPLITTING] = {"value": vector_ivf_maintenance.SPLIT, "detail": {}}
    assert await ivf_build.turn(w.state(), w.env()) == vi.CLUSTERING
    assert w.gens == {}

    del w.slots[SPLITTING]
    assert (await _turns(w))[-1] == vi.READY
    assert list(w.gens) == [1, 2]


async def test_a_build_whose_generation_an_erasure_deleted_trains_again(world: Any) -> None:
    """An erasure's re-centre deletes every generation but the serving one: the build's
    may hold a centroid computed from an erased vector."""
    w = world()
    env = w.env()
    env.spent = lambda: True  # type: ignore[method-assign]  # the turn ends once it trained
    assert await ivf_build.turn(w.state(), env) == vi.CLUSTERING
    assert list(w.gens) == [1] and w.build["detail"]["phase"] != vi.PHASE_TRAIN
    w.gens.clear()  # the erasure's re-centre

    assert (await _turns(w))[-1] == vi.READY

    # trained again, numbered above the one it lost, and every row moved there: the
    # lost one's ids were never stored on a row
    assert list(w.gens) == [2, 3] and w.gens[3].ids.tolist() == [1, 2, 3, 4]
    assert w.generations_named() == [3]
    assert {k[1] for k in w.copy} == {1, 2, 3, 4}
    assert len(w.copy) == BLOBS * PER_BLOB


async def test_no_turn_with_every_index_turned_off(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()

    async def unread() -> None:
        raise AssertionError("read the orgs")

    monkeypatch.setattr(org_registry, "work_refused", unread)
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    assert await ivf_build.run_once(_after([w.state()])) == {}
    # a pass with no namespace of the method reads nothing either
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 1 << 30)
    assert await ivf_build.run_once(_after([w.state(method=vi.HNSW)])) == {}
    assert w.writes == []
    # each reason of the copy is exported from 0, so the first failure is an increase
    counted = build.failed_builds()
    assert {reason for table, reason in counted if table == "chunk_ivf"} == {
        vi.RECALL_CHECK_FAILED,
        vi.DELETES_UNAPPLIED,
    }


async def test_a_large_graph_clusters_its_copy_in_its_clusters_row(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace whose method is `hnsw` and whose copy counts the threshold's rows has
    its copy clustered and checked by the same build, which keeps its progress in the
    `clusters` row and leaves the graph build's `build` row alone; the generation is named
    once it passed its check. The build begins by the copy's count, the one that holds the
    graph (`methods.clustered_enough`), however few rows the graph counts: a copy of hidden
    rows the graph leaves out. A namespace whose method is no longer `hnsw`, or whose copy
    counts fewer rows, gets no turn."""
    w = world()
    rows = BLOBS * PER_BLOB
    assert rows >= settings.vector_method_threshold_documents
    # The graph counts a tenth of the copy's rows: the others are hidden.
    graph = {"reset": w.reset, "model": MODEL, "width": DIM, "rows": rows // 10}
    w.build = {"value": vi.READY, "detail": graph, "age_ms": 0}
    w.slots[COPY] = {"value": vi.READY, "detail": {"model": MODEL, "total": rows}}
    method = [vi.HNSW]

    async def build_state(
        spec: Any, org: str, namespace: str, scope: str = "", *, ch: Any = None
    ) -> IndexState:
        return w.state(method=method[0])

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    monkeypatch.setattr(index_state, "build_state", build_state)
    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)
    monkeypatch.setattr(
        ivf_build, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, dim=DIM)
    )
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)

    def now(states: list[IndexState]) -> build.AfterPass:
        return dataclasses.replace(_after(states), started=time.monotonic())

    first = await ivf_build.run_once(now([w.state(method=vi.HNSW)]))
    assert first == {f"ivf.{w.slots[methods.CLUSTERS_SLOT]['value']}": 1}
    # The deployment's rows, then the copy count of the graph namespace with no clusters
    # build alone; once its `clusters` row is written, its count is not read again.
    assert w.slot_reads[:2] == [(ivf_build._PASS_SLOTS, None), ([COPY], [(ORG, NS)])]
    w.slot_reads.clear()
    outcomes = [first]
    while outcomes[-1] != {"ivf.ready": 1} and len(outcomes) < 10:
        outcomes.append(await ivf_build.run_once(now([w.state(method=vi.HNSW)])))

    assert outcomes[-1] == {"ivf.ready": 1}
    assert all(pairs is None for _, pairs in w.slot_reads)
    assert w.written("build") == [] and w.build == {"value": vi.READY, "detail": graph, "age_ms": 0}
    phases = {(v, d.get("phase")) for v, d in w.written(methods.CLUSTERS_SLOT)}
    assert {(vi.CLUSTERING, vi.PHASE_TRAIN), (vi.VERIFYING, vi.PHASE_VERIFY)} <= phases
    assert w.generations_named() == [2]
    [(_, served)] = w.written(GEN)
    assert served["recall"] >= vi.RECALL_FLOOR_METHOD
    # Once its method is another, the namespace gets no turn, wherever its clusters were.
    w.writes.clear()
    w.slots[methods.CLUSTERS_SLOT] = {"value": vi.CLUSTERING, "detail": {}}
    method[0] = "codes_first"
    assert await ivf_build.run_once(now([w.state(method="codes_first")])) == {}
    assert w.writes == []
    # A copy below the threshold, with no clusters build, gets none either.
    for slot in (methods.CLUSTERS_SLOT, GEN):
        w.slots.pop(slot, None)
    w.slots[COPY]["detail"]["total"] = settings.vector_method_threshold_documents - 1
    method[0] = vi.HNSW
    assert await ivf_build.run_once(now([w.state(method=vi.HNSW)])) == {}
    assert w.writes == []
    # One serving a generation with no clusters build, as after a move from `ivf`, is its
    # upkeep's: no turn, and its count is not read.
    w.slots[COPY]["detail"]["total"] = rows
    w.slots[GEN] = {"value": "2", "detail": {}}
    w.slot_reads.clear()
    assert await ivf_build.run_once(now([w.state(method=vi.HNSW)])) == {}
    assert w.slot_reads == [(ivf_build._PASS_SLOTS, None)] and w.writes == []


async def test_a_graph_the_class_default_asks_for_clusters_its_copy_too(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with no `method` row whose graph the build's discovery asked for (a
    reset and a graph's build row, `vi.asks_graph`) is held by its copy's count as one
    set to `hnsw` is (`methods.clustered_enough`), so the same build clusters its copy in
    its `clusters` row until a generation serves. One of the class default with no graph
    asked for gets no turn, and its copy count is not read."""
    w = world()
    rows = BLOBS * PER_BLOB
    graph = {"method": vi.HNSW, "reset": w.reset, "model": MODEL, "width": DIM, "rows": rows}
    w.build = {"value": vi.READY, "detail": graph, "age_ms": 0}
    w.slots[COPY] = {"value": vi.READY, "detail": {"model": MODEL, "total": rows}}
    asked = w.state(method="")
    assert asked.asks_graph()

    async def build_state(
        spec: Any, org: str, namespace: str, scope: str = "", *, ch: Any = None
    ) -> IndexState:
        return w.state(method="")

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    monkeypatch.setattr(index_state, "build_state", build_state)
    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)
    monkeypatch.setattr(
        ivf_build, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, dim=DIM)
    )
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)

    def now(states: list[IndexState]) -> build.AfterPass:
        return dataclasses.replace(_after(states), started=time.monotonic())

    outcomes = [await ivf_build.run_once(now([w.state(method="")]))]
    while outcomes[-1] != {"ivf.ready": 1} and len(outcomes) < 10:
        outcomes.append(await ivf_build.run_once(now([w.state(method="")])))

    assert outcomes[-1] == {"ivf.ready": 1}
    assert w.written("build") == [] and w.build["detail"] == graph
    assert w.written(methods.CLUSTERS_SLOT) and w.generations_named() == [2]

    w.writes.clear()
    w.slot_reads.clear()
    for slot in (methods.CLUSTERS_SLOT, GEN):
        w.slots.pop(slot, None)
    unasked = w.state(method="", build="", detail={})
    assert not unasked.asks_graph()
    assert await ivf_build.run_once(now([unasked])) == {}
    assert w.writes == [] and w.slot_reads == []


def _serving_graph(w: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace's method is `hnsw`, and its graph build is ready of the newest reset."""
    graph = {"method": vi.HNSW, "reset": w.reset, "model": MODEL, "width": DIM}
    w.build = {"value": vi.READY, "detail": graph, "age_ms": 0}

    async def build_state(
        spec: Any, org: str, namespace: str, scope: str = "", *, ch: Any = None
    ) -> IndexState:
        return w.state(method=vi.HNSW)

    monkeypatch.setattr(index_state, "build_state", build_state)


async def _clusters_turn(w: _World, **over: Any) -> str:
    """One turn of the namespace's clusters build, from its `clusters` row as held."""
    env = w.env(**over)
    state = ivf_build._clusters_state(env.slots, w.state(method=vi.HNSW))
    return await ivf_build.turn(state, env, methods.CLUSTERS_SLOT)


async def test_the_first_clusters_build_of_a_serving_graph_keeps_it_serving(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph namespace's first clusters build, queued while its graph serves (ready, of
    the newest reset, with no erasure's drop to come), says in every row it writes, from
    its wait for a slot to its check, that the graph keeps serving until the clusters
    verify (`vi.GRAPH_KEPT`); one whose row says nothing of it, or queued while the graph
    did not serve, says nothing."""
    w = world()
    _serving_graph(w, monkeypatch)
    serving = w.state(method=vi.HNSW)
    assert ivf_build._clusters_state({}, serving).detail == {vi.GRAPH_KEPT: True}
    for unserved in (
        serving._replace(build=vi.BUILDING),
        serving._replace(detail={**serving.detail, "reset": w.reset - 1}),
        serving._replace(reset_pending=True),
    ):
        assert ivf_build._clusters_state({}, unserved).detail == {}
    held = {(ORG, NS, methods.CLUSTERS_SLOT): {"value": vi.QUEUED, "detail": {}}}
    assert ivf_build._clusters_state(held, serving).detail == {}

    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    taken = budget.Flights()
    taken.take("globex")
    assert await _clusters_turn(w, flights=taken) == vi.QUEUED
    outcomes = [await _clusters_turn(w)]
    while outcomes[-1] not in (vi.READY, vi.FAILED) and len(outcomes) < 10:
        outcomes.append(await _clusters_turn(w))
    written = w.written(methods.CLUSTERS_SLOT)
    assert outcomes[-1] == vi.READY and written[0][0] == vi.QUEUED
    assert all(d.get(vi.GRAPH_KEPT) is True for _, d in written)


async def test_a_clusters_build_keeps_the_graph_it_kept_through_every_reset(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark outlives every later reset: a queued row that still waits for a slot after
    a newer reset keeps it, whether the turn writes nothing or writes the bound that now
    holds it; a ready build and one under way, begun again for a newer reset, keep it;
    and so does a training begun again in the same turn after an erasure deleted its
    generation (`GenerationGone`)."""
    w = world()
    _serving_graph(w, monkeypatch)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 1)
    taken = budget.Flights()
    taken.take("globex")
    limit = "vector_index_builds_in_flight"
    queued = {"method": vi.IVF, vi.LIMIT: limit, vi.GRAPH_KEPT: True}
    w.slots[methods.CLUSTERS_SLOT] = {"value": vi.QUEUED, "detail": dict(queued)}
    w.reset += 1
    assert await _clusters_turn(w, flights=taken) == vi.QUEUED
    assert w.writes == [] and w.slots[methods.CLUSTERS_SLOT]["detail"] == queued
    w.slots[methods.CLUSTERS_SLOT]["detail"][vi.LIMIT] = "vector_index_builds_in_flight_per_org"
    assert await _clusters_turn(w, flights=taken) == vi.QUEUED
    assert w.written(methods.CLUSTERS_SLOT) == [(vi.QUEUED, queued)]

    for value in (vi.READY, vi.CLUSTERING):
        w.writes.clear()
        began = {"method": vi.IVF, "reset": w.reset, "model": MODEL, vi.GRAPH_KEPT: True}
        w.slots[methods.CLUSTERS_SLOT] = {"value": value, "detail": began}
        w.reset += 1
        await _clusters_turn(w)
        again = w.written(methods.CLUSTERS_SLOT)
        assert again and again[0][1]["reset"] == w.reset
        assert all(d.get(vi.GRAPH_KEPT) is True for _, d in again)

    w = world()
    _serving_graph(w, monkeypatch)
    w.slots[methods.CLUSTERS_SLOT] = {"value": vi.QUEUED, "detail": {vi.GRAPH_KEPT: True}}
    env = w.env()
    env.spent = lambda: True  # type: ignore[method-assign]  # the turn ends once it trained
    state = ivf_build._clusters_state(env.slots, w.state(method=vi.HNSW))
    assert await ivf_build.turn(state, env, methods.CLUSTERS_SLOT) == vi.CLUSTERING
    assert list(w.gens) == [1]
    w.gens.clear()  # the erasure's re-centre
    w.writes.clear()
    outcomes = [await _clusters_turn(w)]
    while outcomes[-1] not in (vi.READY, vi.FAILED) and len(outcomes) < 10:
        outcomes.append(await _clusters_turn(w))
    written = w.written(methods.CLUSTERS_SLOT)
    assert outcomes[-1] == vi.READY and list(w.gens) == [2, 3]
    assert written[0][1]["phase"] == vi.PHASE_TRAIN
    assert all(d.get(vi.GRAPH_KEPT) is True for _, d in written)
    assert ivf_build._carried({vi.GRAPH_KEPT: True, "generation": 3}) == {
        ivf_build.NUMBERED: 3,
        vi.GRAPH_KEPT: True,
    }
    assert ivf_build._carried({"generation": 3}) == {ivf_build.NUMBERED: 3}


async def test_a_queued_clusters_build_takes_its_place_by_when_it_was_queued(
    world: Any,
) -> None:
    """A graph namespace's clusters build queued before an `ivf` build takes a freed slot
    first: both are ordered by the time their row stamped when it was queued, and one
    whose row holds none waits last."""
    w = world()
    older, newer = "2026-01-02 03:04:05.000", "2026-01-02 03:09:05.000"

    def queued(at: str | None) -> IndexState:
        return w.state(build=vi.QUEUED, detail={vi.QUEUED_AT: at} if at else {})

    clusters = ivf_build._clusters_state(
        {(ORG, NS, methods.CLUSTERS_SLOT): {"value": vi.QUEUED, "detail": {vi.QUEUED_AT: older}}},
        w.state(method=vi.HNSW),
    )
    order = sorted([queued(None), queued(newer), clusters], key=ivf_build._turn_order)
    assert [s.detail.get(vi.QUEUED_AT) for s in order] == [older, newer, None]
    assert ivf_build._turn_order(w.state(build=vi.CLUSTERING)) < ivf_build._turn_order(clusters)


async def test_a_graph_namespaces_clusters_build_trains_on_whatever_its_copy_holds(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graph namespace's clusters build begins by its copy's count, the one that holds
    its graph until a generation serves (`methods.clustered_enough`): it trains on the
    rows the copy holds when it begins, though deletes since that count left fewer than
    the threshold, which read an `ivf` copy as one cluster, and serves a generation. A
    copy that holds no row is read as one cluster, and trains once it holds one."""

    def graph(vectors: dict[str, np.ndarray]) -> Any:
        """The world of a namespace whose method is `hnsw`."""
        w = world(vectors)

        async def build_state(
            spec: Any, org: str, namespace: str, scope: str = "", *, ch: Any = None
        ) -> Any:
            return w.state(method=vi.HNSW)

        monkeypatch.setattr(index_state, "build_state", build_state)
        return w

    async def clusters_turns(most: int = 10) -> list[str]:
        out: list[str] = []
        while out[-1:] not in ([vi.READY], [vi.FAILED]) and len(out) < most:
            env = w.env()
            state = ivf_build._clusters_state(env.slots, w.state(method=vi.HNSW))
            out.append(await ivf_build.turn(state, env, methods.CLUSTERS_SLOT))
        return out

    w = graph({u: v for u, v in list(_vectors().items())[:150]})
    assert len(w.chunks) < settings.vector_method_threshold_documents

    assert (await clusters_turns())[-1] == vi.READY
    [(value, began), *_] = w.written(methods.CLUSTERS_SLOT)
    assert (value, began["phase"], began["rows"]) == (vi.CLUSTERING, vi.PHASE_TRAIN, 150)
    assert w.written("build") == [] and len(w.generations_named()) == 1

    w = graph({})
    assert await clusters_turns() == [vi.READY]
    assert w.slots[methods.CLUSTERS_SLOT]["detail"]["reason"] == ivf_build.ONE_CLUSTER
    assert w.written(GEN) == []
    w.chunks = dict(list(_vectors().items())[:150])
    await w.fill_copy(w.chunks)
    aged = vi.AUDIT_SECONDS * 1000
    env = w.env()
    state = ivf_build._clusters_state(env.slots, w.state(method=vi.HNSW))
    await ivf_build.turn(state._replace(build_age_ms=aged), env, methods.CLUSTERS_SLOT)
    assert w.slots[methods.CLUSTERS_SLOT]["detail"]["phase"] != vi.PHASE_FILL


async def test_a_pass_reads_no_clusters_row_the_graph_turns_read(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `clusters` rows the `hnsw` turns' flight count read reach the clusters builds
    with the pass (`build.AfterPass.clusters`): the pass reads its own rows alone, and a
    namespace's clusters build goes on from its row as read there. With no graph
    namespace to take, it reads no `clusters` row at all."""
    w = world()
    w.slots[GEN] = {"value": methods.generation_value(2, "a1b2"), "detail": {}}
    current = {"method": vi.IVF, "reset": w.reset, "model": MODEL}
    clusters = {"org": ORG, "namespace": NS, "slot": methods.CLUSTERS_SLOT, "age_ms": 0}

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)
    monkeypatch.setattr(
        ivf_build, "get_embedder", lambda: SimpleNamespace(model_name=MODEL, dim=DIM)
    )
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    read = [{**clusters, "value": vi.READY, "detail": current}]
    after = dataclasses.replace(_after([w.state(method=vi.HNSW)]), clusters=read)

    assert await ivf_build.run_once(after) == {"ivf.ready": 1}
    assert w.slot_reads == [(ivf_build._OWN_SLOTS, None)] and w.writes == []

    w.slot_reads.clear()
    await ivf_build.run_once(_after([w.state()]))
    assert w.slot_reads[0] == (ivf_build._OWN_SLOTS, None)


@pytest.mark.parametrize("value", [vi.QUEUED, vi.VERIFYING, vi.FAILED, vi.READY])
async def test_no_turn_for_a_move_to_ivf_until_the_graph_build_turned_it_off(
    world: Any, value: str
) -> None:
    """A move's `build` row is the move check's, and once it passed the graph build's,
    which drops the graph it moved from and writes `off`: the `ivf` build begins only
    after that."""
    w = world()
    served = vi.IVF if value == vi.READY else vi.HNSW
    moved = w.state(build=value, detail={"method": vi.IVF, vi.SERVING: served})
    assert await ivf_build.run_once(_after([moved])) == {}
    assert w.writes == []


async def test_no_turn_over_a_graph_row_written_over_a_move_to_ivf(world: Any) -> None:
    """A graph turn that read the state before a set to `ivf` may write its row over the
    move's: the graph build queues that move again (`build.lost_move`), and the `ivf`
    build begins over no row but none, `off` and its own."""
    w = world()
    graph = {"reset": 0, "model": "m", "width": 4, vi.GRAPH_BYTES: 10}
    assert await ivf_build.run_once(_after([w.state(build=vi.READY, detail=graph)])) == {}
    assert w.writes == []


async def test_no_turn_beside_a_process_below_the_centroids_migration(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()
    asked: list[int] = []

    async def read_below(ch: Any, migration: int) -> tuple[int, bool]:
        asked.append(migration)
        return 0, True

    monkeypatch.setattr(instances, "read_below", read_below)
    monkeypatch.setattr(ivf_build, "get_client", lambda: None)

    assert await ivf_build.run_once(_after([w.state()])) == {"ivf.waiting": 1}
    assert asked == [ivf.CENTROIDS_MIGRATION]
    assert w.writes == []


async def test_a_rewrite_deletes_the_moved_rows_of_consecutive_batches_together(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batches of 40 rows, deletes of 64 keys: each delete is full but the last, and the
    cursor the build row holds never passes a row whose delete is unsent."""
    w = world()  # 400 fresh-tier rows the rewrite moves
    monkeypatch.setattr(ivf_build, "BATCH_ROWS_MAX", 40)
    width = ch_params.rendered_width(min(w.copy))
    monkeypatch.setattr(copy_repo, "REWRITE_DELETE_BYTES", 64 * width + 2)

    assert (await _turns(w))[-1] == vi.READY

    assert w.deletes == [64] * 6 + [16]
    assert {k[1] for k in w.copy} == {1, 2, 3, 4} and len(w.copy) == len(w.chunks)
    cursors = [d["cursor"] for _, d in w.written("build") if "cursor" in d]
    assert {tuple(c) for c in cursors} <= {(0, 0, "", 0, 0), *map(tuple, w.deleted_to)}


async def test_a_rewrite_stopped_between_its_insert_and_its_delete_moves_no_row_twice(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn stopped after a batch's insert and before the delete of its former rows
    leaves the saved cursor behind them: the next turn reads them again, inserts none
    whose key a cluster holds already, and deletes their former rows."""
    w = world()  # fresh-tier rows the rewrite moves
    monkeypatch.setattr(ivf_build, "BATCH_ROWS_MAX", 40)
    moved: Counter[str] = Counter()  # the rows each rewrite insert put into a cluster
    insert = w.insert_copy_rows

    async def counted(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        await insert(rows)
        if w.build["detail"].get("phase") == vi.PHASE_REWRITE:
            moved.update(r["source_uri"] for r in rows)

    monkeypatch.setattr(copy_repo, "insert_copy_rows", counted)
    env = w.env()

    def stopped() -> bool:
        if moved:
            raise pass_context.PassStopped
        return False

    env.spent = stopped  # type: ignore[method-assign]
    with pytest.raises(pass_context.PassStopped):
        for _ in range(5):  # the turn of the training, then the rewrite's
            await ivf_build.turn(w.state(), env)
    assert moved.total() == 40 and w.deletes == []

    assert (await _turns(w))[-1] == vi.READY

    assert set(moved) == set(w.chunks) and set(moved.values()) == {1}
    assert len(w.copy) == len(w.chunks) and {k[1] for k in w.copy} == {1, 2, 3, 4}


async def _served(w: _World) -> None:
    """Serve the first generation, then reset the build for a cause that erases no row
    (a restore's)."""
    assert (await _turns(w))[-1] == vi.READY
    w.reset += 1


async def _erase(w: _World, gone: Collection[tuple[int, int, str, int, int]]) -> None:
    """An erasure of the copy rows `gone` that resets the build, as the `chunk_ivf.delete`
    step of a build before the re-centre runs while the build is stopped: every
    generation of the namespace, with the `generation` row emptied but for the ids
    (`saga_steps._forget_centroids`), then the rows and their chunks, then the reset
    that begins the build again."""
    await saga_steps._forget_centroids(ORG, [NS])
    for k in gone:
        del w.copy[k]
        w.chunks.pop(k[2], None)
    w.reset += 1


async def test_a_rewrite_bounds_its_unapplied_deletes_and_the_check_waits_for_all(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse applies a delete every third read of them: no batch begins while
    `copy_repo.REWRITE_DELETES_AHEAD` are unapplied, and the check begins once none is,
    since until then a moved row is read under both its clusters. A turn reads them once
    and leaves the build waiting, the count in its detail, rather than sleep on them."""
    w = world()
    monkeypatch.setattr(ivf_build, "BATCH_ROWS_MAX", 20)
    width = ch_params.rendered_width(min(w.copy))
    monkeypatch.setattr(copy_repo, "REWRITE_DELETE_BYTES", 20 * width + 2)
    monkeypatch.setattr(copy_repo, "REWRITE_DELETES_AHEAD", 3)
    w.apply_every = 3

    assert (await _turns(w, most=80))[-1] == vi.READY

    assert w.deletes == [20] * 20
    assert max(w.batch_reads) < 3 and max(w.unapplied_seen) == 3
    assert w.unapplied_at_exact and set(w.unapplied_at_exact) == {0}
    waits = [d[ivf_build.WAITING] for _, d in w.written("build") if ivf_build.WAITING in d]
    assert waits and ivf_build.WAITING not in w.build["detail"]


async def test_a_build_that_waits_for_its_deletes_reads_them_once_a_turn_and_then_fails(
    world: Any, failed: list[str]
) -> None:
    """Deletes ClickHouse never applies: each turn reads them once and writes nothing
    after the first, so the row's age is the wait's, and the build fails, counted, once
    it has waited `DELETES_WAIT_SECONDS`."""
    w = world()
    half = sorted(w.chunks)[::2]  # fresh-tier rows the rewrite moves
    await w.insert_copy_rows(vector_copy.copy_rows([_chunk(u, w.chunks[u]) for u in half]))
    w.apply_every = 10**9  # ClickHouse never applies them

    assert (await _turns(w))[-1] == vi.VERIFYING
    assert w.unapplied == len(w.deletes) > 0 and w.exact_scans == []
    assert w.build["detail"][ivf_build.WAITING] == w.unapplied
    writes, reads = len(w.writes), w.unapplied_reads

    assert await ivf_build.turn(w.state(build_age_ms=1_000), w.env()) == vi.VERIFYING
    assert len(w.writes) == writes and w.unapplied_reads == reads + 1

    aged = ivf_build.DELETES_WAIT_SECONDS * 1000
    assert await ivf_build.turn(w.state(build_age_ms=aged), w.env()) == vi.FAILED
    assert w.build["detail"]["reason"] == vi.DELETES_UNAPPLIED
    assert failed == [vi.DELETES_UNAPPLIED] and w.written(GEN) == []


async def test_a_retrain_after_an_erasure_keeps_the_ids_and_empties_a_cluster(
    world: Any,
) -> None:
    """The erasure deletes every generation and names none, keeping the ids, so reads
    scan the copy as one cluster; the retrain moves each centroid to the mean of the
    rows left in it, with no generation stored to start from."""
    w = world()
    assert (await _turns(w))[-1] == vi.READY
    first, deleted = w.gens[2], list(w.deletes)
    w.slots[GEN]["detail"]["clusters_capped_by"] = ivf.CAPPED_ROUTER  # as a capped one says
    gone = {k for k in w.copy if k[2].startswith("doc://2/")}  # every row of one cluster
    [emptied] = {k[1] for k in gone}

    await _erase(w, gone)

    assert w.gens == {}
    assert w.slots[GEN] == {
        "value": "",
        "detail": {"ids": [1, 4], "clusters_capped_by": ivf.CAPPED_ROUTER},
    }
    assert (await _turns(w))[-1] == vi.READY

    assert list(w.gens) == [3]
    assert w.gens[3].ids.tolist() == first.ids.tolist()
    assert ivf.empty_ids(w.gens[3].ids, w.gens[3].matrix) == (emptied,)
    assert w.gens[3].rows[emptied] == 0
    value, detail = w.written(GEN)[-1]
    assert methods.generation_of(value) == 3 and detail["clusters"] == 3
    assert detail["clusters_capped_by"] == ivf.CAPPED_ROUTER
    # no row moved: every survivor is in its cluster already
    assert w.deletes == deleted
    assert {k[1] for k in w.copy} == set(first.ids.tolist()) - {emptied}
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.READY
    assert w.deleted_below == [3] and list(w.gens) == [3]


async def test_a_failed_retrain_keeps_the_generation_it_served(
    world: Any, failed: list[str]
) -> None:
    """After a reset that erased no row, the generation that passed its check keeps
    serving, and reads keep routing by its centroids; only the failed one is deleted
    once no read routes by it."""
    w = world()
    await _served(w)
    w.good_from = (1_000, 99)  # the retrain's check never passes

    assert (await _turns(w))[-1] == vi.FAILED

    assert failed == [vi.RECALL_CHECK_FAILED]
    assert w.generations_named() == [2] and list(w.gens) == [1, 2, 3]
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.FAILED
    assert w.deleted_below == [4] and list(w.gens) == [2]


async def test_an_erasure_whose_retrain_fails_leaves_no_centroid_of_the_erased_chunk(
    world: Any, failed: list[str]
) -> None:
    """A centroid can be one chunk's vector: here the mean of a cluster of that one row.
    The erasure deletes every generation before the retrain begins, so when the retrain
    fails its check no stored centroid is that vector at any point, and no `generation`
    row names one: reads scan the copy as one cluster."""
    w = world()
    assert (await _turns(w))[-1] == vi.READY
    lone = np.zeros(DIM, dtype=np.float32)
    lone[DIM - 1] = 1.0
    served = w.gens[2]
    cid = int(served.ids[-1]) + 1
    w.gens[2] = vector_centroids.Generation(
        ids=np.append(served.ids, cid).astype(np.uint32),
        matrix=np.vstack([served.matrix, lone]),
        rows={**served.rows, cid: 1},
    )
    w.slots[GEN]["detail"]["ids"] = [int(served.ids[0]), cid]
    uri = "doc://lone/000"
    w.chunks[uri] = lone
    await w.insert_copy_rows(
        vector_copy.copy_rows(
            [_chunk(uri, lone)], clusters={(ORG, NS, MODEL): ivf.Assigned([cid], 72)}
        )
    )
    w.good_from = (1_000, 99)  # the retrain's check never passes

    def stored() -> list[np.ndarray]:
        return [row for g in w.gens.values() for row in g.matrix]

    await _erase(w, {k for k in w.copy if k[2] == uri})
    assert stored() == []

    assert (await _turns(w))[-1] == vi.FAILED

    assert failed == [vi.RECALL_CHECK_FAILED]
    assert list(w.gens) == [3] and cid in ivf.empty_ids(w.gens[3].ids, w.gens[3].matrix)
    assert not any(np.allclose(row, lone, atol=1e-3) for row in stored())
    assert w.slots[GEN]["value"] == "" and w.generations_named() == [2, 0]
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.FAILED
    assert w.gens == {}


async def test_a_retrain_that_finds_no_row_left_reads_the_namespace_as_one_cluster(
    world: Any,
) -> None:
    w = world()
    assert (await _turns(w))[-1] == vi.READY
    await _erase(w, set(w.copy))  # an erasure of the namespace's one writer

    assert await ivf_build.turn(w.state(), w.env()) == vi.READY

    # the ids are dropped too: a namespace that grows again clusters afresh
    assert w.written(GEN)[-1] == ("", {})
    assert w.build["detail"]["reason"] == ivf_build.ONE_CLUSTER
    assert w.build["detail"]["prune"] == 3 and w.gens == {}
    assert await ivf_build.turn(w.state(build_age_ms=build.unread_after_ms()), w.env()) == vi.READY
    assert w.gens == {}
    # read as one cluster, its later turns stay ready
    assert await ivf_build.turn(w.state(), w.env()) == vi.READY


async def test_a_build_under_way_begun_again_for_a_newer_reset_keeps_its_slot(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    # begun, with too little of the pass left to train
    late = w.env(started=time.monotonic() - build.PASS_BUDGET_SECONDS + ivf_build.TRAIN_SECONDS / 2)
    assert await ivf_build.turn(w.state(), late) == vi.CLUSTERING
    w.reset += 1
    flights = budget.flights([w.state()])
    assert flights.wait(ORG)  # the org's one slot is this build's

    assert await ivf_build.turn(w.state(), w.env(flights=flights)) == vi.VERIFYING

    assert vi.LIMIT not in w.build["detail"] and w.build["detail"]["reset"] == w.reset
    assert w.gens  # it trained in the same turn


async def test_a_training_begins_with_time_left_and_stops_at_the_passs_deadline_or_limit(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world()
    deadlines: list[float] = []
    real = ivf.train

    def train(
        sample: np.ndarray, clusters: int, *, seed: int, deadline: float, stop: Any
    ) -> ivf.Trained:
        deadlines.append(deadline)
        assert stop is pass_context.check_stop  # a stopped pass ends the training
        return real(sample, clusters, seed=seed, deadline=deadline, stop=stop)

    monkeypatch.setattr(ivf, "train", train)
    late = w.env(started=time.monotonic() - build.PASS_BUDGET_SECONDS + ivf_build.TRAIN_SECONDS / 2)
    assert await ivf_build.turn(w.state(), late) == vi.CLUSTERING
    assert deadlines == [] and w.gens == {}
    assert w.build["detail"]["phase"] == vi.PHASE_TRAIN

    env = w.env()
    env.spent = lambda: True  # type: ignore[method-assign]  # the turn ends once it trained
    assert await ivf_build.turn(w.state(), env) == vi.CLUSTERING
    assert deadlines == [env.deadline] and list(w.gens) == [1]

    # a pass whose deadline is past the fill limit trains inside the limit, which an
    # erasure waits out from the training's stamp
    w = world()
    far = w.env(started=time.monotonic() + build.PASS_BUDGET_SECONDS)
    far.spent = lambda: True  # type: ignore[method-assign]  # the turn ends once it trained
    began = time.monotonic()
    assert await ivf_build.turn(w.state(), far) == vi.CLUSTERING
    limit = deadlines[-1] - copy_repo.FILL_SECONDS
    assert began <= limit <= time.monotonic() and deadlines[-1] < far.deadline


async def test_a_reset_during_the_check_serves_nothing(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The serve stamps its start and reads the state again: a reset that lands while
    the check scans leaves no `generation` row and no `ready` build."""
    w = world()
    scan = w.exact_copy_neighbours

    async def reset_once(*args: Any, **kwargs: Any) -> dict[tuple[str, int, int], float]:
        if not w.exact_scans:
            w.reset += 1  # an erasure's reset
        return await scan(*args, **kwargs)

    monkeypatch.setattr(copy_repo, "exact_copy_neighbours", reset_once)
    outs = []
    while not w.exact_scans and len(outs) < 5:
        outs.append(await ivf_build.turn(w.state(), w.env()))

    assert outs[-1] == "waiting"
    assert w.written(GEN) == [] and vi.READY not in {v for v, _ in w.written("build")}


def test_probes_that_cover_every_cluster_widen_nothing(world: Any) -> None:
    world()  # its scan threshold, which four clusters of ten rows stay within
    cents = ivf.Centroids(
        generation=1,
        matrix=np.eye(BLOBS, DIM, dtype=np.float32),
        ids=np.arange(1, BLOBS + 1, dtype=np.uint32),
        sizes=dict.fromkeys(range(1, BLOBS + 1), 10),
        band=0,
    )
    assert ivf_build.widens(cents, 1) and ivf_build.widens(cents, BLOBS - 1)
    assert not ivf_build.widens(cents, BLOBS) and not ivf_build.widens(cents, BLOBS * 2)


def test_probes_that_cover_every_routed_cluster_widen_nothing(world: Any) -> None:
    """Fails when an emptied cluster, which every read probes and no route takes, counts
    as one more that doubled probes would reach: a check whose probes cover every other
    cluster would run another recall round that reads nothing new."""
    world()
    matrix = np.eye(BLOBS, DIM, dtype=np.float32)
    matrix[-1] = 0
    cents = ivf.Centroids(
        generation=1,
        matrix=matrix,
        ids=np.arange(1, BLOBS + 1, dtype=np.uint32),
        sizes=dict.fromkeys(range(1, BLOBS + 1), 10),
        band=0,
        empty=(BLOBS,),
    )
    assert ivf_build.widens(cents, 1)
    assert not ivf_build.widens(cents, BLOBS - 1)


async def _until_checked(w: _World, env: ivf_build.Pass) -> str:
    """Turns under `env` until the build has begun its check."""
    for _ in range(5):
        out = await ivf_build.turn(w.state(), env)
        if w.exact_scans or out not in (vi.CLUSTERING, vi.VERIFYING):
            return out
    raise AssertionError(w.build)


async def test_a_check_cut_by_the_budget_goes_on_with_what_it_scanned(world: Any) -> None:
    w = world()
    env = w.env()
    env.spent = lambda: len(w.exact_scans) >= 10  # type: ignore[method-assign]

    assert await _until_checked(w, env) == vi.VERIFYING

    kept = w.build["detail"]["recall_reference"]
    assert len(kept["keys"]) == vi.RECALL_SAMPLE_VECTORS and len(kept["exact"]) == 10
    assert w.written(GEN) == []

    assert await ivf_build.turn(w.state(), w.env()) == vi.READY

    # each sampled vector was scanned once, over the two turns
    assert len(w.exact_scans) == len(set(w.exact_scans)) == vi.RECALL_SAMPLE_VECTORS
    assert "recall_reference" not in w.build["detail"]

    # a check whose sampled row is gone samples again
    w2 = world()
    env = w2.env()
    env.spent = lambda: len(w2.exact_scans) >= 10  # type: ignore[method-assign]
    assert await _until_checked(w2, env) == vi.VERIFYING
    first = w2.exact_scans[0]
    del w2.copy[next(k for k in w2.copy if (k[2], k[3], k[4]) == first)]
    assert await ivf_build.turn(w2.state(), w2.env()) == vi.READY
    assert len(w2.exact_scans) == 10 + vi.RECALL_SAMPLE_VECTORS


async def test_a_failed_build_begins_again_a_day_after_its_failure(
    world: Any, monkeypatch: pytest.MonkeyPatch, failed: list[str]
) -> None:
    w = world()
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    w.good_from = (1_000, 99)  # never
    assert (await _turns(w))[-1] == vi.FAILED
    retry_ms = ivf_build.FAILED_RETRY_SECONDS * 1000
    # its generation deleted once no read routes by it, it stays failed for a day
    assert await ivf_build.turn(w.state(build_age_ms=retry_ms - 1), w.env()) == vi.FAILED
    assert w.gens == {}
    assert await ivf_build.turn(w.state(build_age_ms=retry_ms - 1), w.env()) == vi.FAILED
    assert w.gens == {}

    assert await ivf_build.turn(w.state(build_age_ms=retry_ms), w.env()) == vi.VERIFYING
    assert (await _turns(w))[-1] == vi.FAILED

    # trained again, numbered and sampled above the failed one, and counted again
    assert list(w.gens) == [3, 4] and failed == [vi.RECALL_CHECK_FAILED] * 2
    # each training's sample and each check's are drawn under their own generation
    assert w.sample_seeds == [1, 2, 3, 4]


async def test_the_queued_builds_of_every_method_reach_the_gauge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from server.knowledge.app import vector_index_build

    handed: list[build.AfterPass] = []

    async def after_pass(after: build.AfterPass) -> dict[str, int]:
        handed.append(after)
        return {"ivf.queued": 2}

    async def build_states(spec: Any, *, ch: Any = None) -> list[IndexState]:
        return []

    async def work_refused() -> list[str]:
        return ["globex"]

    read: list[list[str] | None] = []

    async def pass_flights(plane: Any, states: Any, others: Any, refused: Any, _: Any) -> Any:
        read.append(refused)
        return budget.Flights()

    monkeypatch.setattr(index_state, "build_states", build_states)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(build, "pass_flights", pass_flights)
    budget.reset_levels()
    plane = vector_index_build.DOCUMENTS
    hooks = replace(plane.hooks, resume_cursor=lambda: str(time.time()))
    plane = replace(plane, hooks=hooks, after_pass=after_pass)

    assert await build.run_once(plane) == {"ivf.queued": 2}

    [after] = handed
    assert after.refused == ["globex"] and after.clusters is None
    # no turn ran, so no build in flight was read: the first call reads them, once
    assert read == []
    flights = await after.flights()
    assert await after.flights() is flights and read == [["globex"]]
    assert budget.levels()[plane.spec.index_name].queued == 2


async def test_a_graph_namespaces_clusters_build_holds_a_build_slot_of_its_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose graph is asked for, by its `method` row or by the class default,
    builds its clusters in its `clusters` row, which no build row holds: while it
    clusters or is checked, it holds a build slot of its org beside the build rows
    (`build.pass_flights`); a ready one, one of a namespace whose method is another or
    whose default graph is not asked for, and one of an org that takes no work hold none. The plane's rows are
    read once, by its caller, and another index's by the count."""
    from server.knowledge.app import vector_index_build
    from server.memory.app import vector_index_build as memory_build

    def state(
        org: str, namespace: str, method: str, value: str = vi.READY, *, asked: bool = False
    ) -> IndexState:
        # `asked`: no `method` row, and the reset and graph build row the discovery wrote.
        detail = {"method": vi.HNSW} if asked else {}
        return IndexState(org, namespace, method, 0, int(asked), False, value, 0, detail, {})

    states = [
        state(ORG, "a", vi.HNSW),
        state(ORG, "b", vi.HNSW),
        state(ORG, "c", vi.IVF),
        state("globex", "d", vi.HNSW),
        state("initech", "e", vi.HNSW, vi.BUILDING),
        state("hooli", "f", "", asked=True),
        state("hooli", "g", ""),
    ]
    rows = {
        (ORG, "a"): vi.CLUSTERING,
        (ORG, "b"): vi.READY,
        (ORG, "c"): vi.VERIFYING,
        ("globex", "d"): vi.VERIFYING,
        ("initech", "e"): vi.VERIFYING,
        ("hooli", "f"): vi.CLUSTERING,
        ("hooli", "g"): vi.CLUSTERING,
    }
    read: list[list[str]] = []

    async def read_slots(spec: Any, slots: list[str], **_: Any) -> list[dict[str, Any]]:
        read.append(list(slots))
        if slots in ([methods.SHADOW_BUILD_SLOT], [methods.MEMORY_SHADOW_BUILD_SLOT]):
            return []  # no derived shadow's build is under way
        return [
            {"org": o, "namespace": n, "slot": methods.CLUSTERS_SLOT, "value": v}
            for (o, n), v in rows.items()
        ]

    monkeypatch.setattr(index_state, "read_slots", read_slots)
    plane = vector_index_build.DOCUMENTS
    shadow_builds = [methods.SHADOW_BUILD_SLOT]  # `IndexSpec.side_builds`, read by every pass

    clusters = await build.clusters_rows(plane.spec, states)
    flights = await build.pass_flights(plane, states, {}, ["globex"], clusters)

    assert read == [[methods.CLUSTERS_SLOT], shadow_builds]
    # acme's clustering graph and initech's graph build, then initech's clusters check,
    # and the clusters of hooli's graph the class default asks for
    held = budget.Flights(4, Counter({ORG: 1, "initech": 2, "hooli": 1}))
    assert flights == held
    # The memory plane's pass reads the documents' rows itself, as another index's, and
    # its own shadow's builds.
    read.clear()
    others = {plane.spec: states}
    flights = await build.pass_flights(memory_build.MEMORY, [], others, ["globex"], [])
    memory_builds = [methods.MEMORY_SHADOW_BUILD_SLOT]
    assert read == [[methods.CLUSTERS_SLOT], shadow_builds, memory_builds]
    assert flights == held
    # with no namespace whose method is `hnsw`, no `clusters` row is read
    read.clear()
    ivf_only = [state(ORG, "c", vi.IVF)]
    assert await build.clusters_rows(plane.spec, ivf_only) == []
    flights = await build.pass_flights(plane, ivf_only, {}, [], [])
    assert read == [shadow_builds] and flights == budget.Flights()


async def test_a_memory_index_reads_no_clusters_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Memory clusters no copy for a graph, so its index has no `clusters` rows to read,
    even where every namespace asks for its graph."""
    from server.memory.app import vector_index_build as memory_build

    async def read_slots(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise AssertionError("a memory index read its clusters rows")

    monkeypatch.setattr(index_state, "read_slots", read_slots)
    states = [IndexState(ORG, n, vi.HNSW, 0, 0, False, vi.READY, 0, {}, {}) for n in "ab"]
    assert all(s.asks_graph() for s in states)

    assert await build.clusters_rows(memory_build.MEMORY.spec, states) == []


def test_a_batch_of_wide_vectors_holds_fewer_rows() -> None:
    """A rewrite batch's vectors are Python floats until its insert: past 1,024 values a
    vector, a batch holds as many values as 4,096 rows of 1,024."""
    assert ivf_build.batch_rows(256) == ivf_build.batch_rows(1_024) == ivf_build.BATCH_ROWS_MAX
    assert ivf_build.batch_rows(3_072) == 1_365
    assert ivf_build.batch_rows(3_072) * 3_072 <= ivf_build.BATCH_VALUES
    assert ivf_build.batch_rows(10**7) == 1

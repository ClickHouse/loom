"""A derived shadow's clusters, trained within its label sets
(`server/knowledge/domain/shadow_clusters.py`, `server/knowledge/app/shadow_clusters.py`).

A defect these fail on: a cluster that takes rows of two label sets, or a set 0 or a set
below the scan threshold that takes clusters; a row assigned to another set's cluster; a
read that routes a set the reader does not hold, reads a clustered set whole or skips
its fresh tier, or routes set 0; a recall check whose exact side is not the rows the
label predicate gives a reader of the set, that counts the sampled row as its own
neighbour, that serves below the floor, that samples past its bound, or that scans again
what a cut check scanned; an erasure that deletes a shadow's rows and leaves its
centroids; a delete outside the lease that records a shadow's clusters under the
shadow's own name, where no state row may be written; an erasure that drops a shadow's
clusters before a write the build stamped may still commit; a load that keeps a
generation under a value its row does not hold, or reads that row behind the org's
cached state; and a build turn that reads the rows of a set it does not cluster, moves
rows while a read may route by a generation it served, moves rows or writes centroids
with no start stamped first for an erasure to wait out, waits on its deletes or stays
failed past its limit, leaves its clusters after its method moved off `ivf`, with every
index turned off too, keeps a generation an erasure deleted, prunes a generation a read
may still route by, re-centres into other ids, loses its queued place when its wait
changes, reads again a set its probes no longer widen, or misses a set its hourly look
should cluster.
"""

from __future__ import annotations

import contextlib
import json
import time
import types
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest

from server.core import instances, naming, org_registry
from server.core.vectors.index import (
    budget,
    build,
    ivf,
    methods,
    thresholds,
    vector_centroids,
)
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import DERIVED_SCOPE
from server.erasure.app import saga_steps
from server.knowledge.app import (
    search,
    shadow_copy,
    shadow_routers,
    vector_index_build,
    vector_ivf_build,
    vector_ivf_maintenance,
)
from server.knowledge.app import shadow_clusters as app
from server.knowledge.domain import shadow_clusters as domain
from server.knowledge.domain import vector_copy as copy_vectors
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre
from server.settings import VECTOR_BUILDS_SETTING, VECTOR_ORG_BUILDS_SETTING, settings

TARGET = "team"
SHADOW = naming.shadow_of(TARGET)


def _unit(*rows: Sequence[float]) -> np.ndarray:
    matrix = np.asarray(rows, dtype=np.float32)
    return matrix / np.linalg.norm(matrix, axis=1, keepdims=True)


def test_plan_gives_each_large_set_a_run_of_its_own_in_set_order() -> None:
    """Set 0 and a set below the threshold take none; the runs follow each other from
    `first`, each set's as many clusters as its rows give."""
    sizes = {0: 50_000, 7: 30_000, 3: 20_000, 9: 999}
    runs = domain.plan(sizes, min_rows=1_000, target_rows=10_000, dim=8, first=5)
    k3 = ivf.clusters_for(20_000, 10_000, 8)[0]
    k7 = ivf.clusters_for(30_000, 10_000, 8)[0]
    assert runs == [
        domain.SetRun(3, 5, 5 + k3 - 1),
        domain.SetRun(7, 5 + k3, 5 + k3 + k7 - 1),
    ]
    assert domain.runs_of(domain.detail_of(runs)) == runs
    # One cluster is a whole read.
    assert domain.plan({4: 1_500}, min_rows=1_000, target_rows=10_000, dim=8, first=1) == []
    assert domain.runs_of("broken") == [] and domain.runs_of([["x", 1, 2]]) == []


def test_each_set_routes_and_assigns_by_its_own_centroids_alone() -> None:
    """A vector of set 1 nearest a centroid of set 2 still takes a cluster of set 1's
    run: each set's centroids are a slice of the generation."""
    runs = [domain.SetRun(1, 10, 11), domain.SetRun(2, 12, 13)]
    ids = np.arange(10, 14, dtype=np.uint32)
    matrix = _unit([1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 1])
    by_set = domain.by_set(4, ids, matrix, {10: 5, 11: 6, 12: 7, 13: 8}, runs, fresh={1: 3})
    assert list(by_set[1].ids) == [10, 11] and list(by_set[2].ids) == [12, 13]
    assert by_set[1].sizes == {10: 5, 11: 6, 0: 3}
    assert by_set[2].sizes == {12: 7, 13: 8, 0: 0}
    near_set_2 = [[0.0, 0.1, 1.0]]
    assert ivf.assign_rows(near_set_2, by_set[1]) == [11]
    assert ivf.assign_rows(near_set_2, by_set[2]) == [12]
    # A run the generation holds no id of is left out.
    assert set(domain.by_set(4, ids, matrix, {}, [domain.SetRun(5, 20, 21)])) == set()


def test_a_read_routes_each_clustered_set_it_holds_and_reads_the_others_whole() -> None:
    runs = [domain.SetRun(1, 10, 11)]
    ids = np.array([10, 11], dtype=np.uint32)
    matrix = _unit([1, 0], [0, 1])
    held = {
        SHADOW: domain.ShadowClusters(
            4, domain.by_set(4, ids, matrix, {10: 50, 11: 50}, runs, fresh={1: 2})
        )
    }
    pairs = [(SHADOW, 0), (SHADOW, 1), (SHADOW, 2), ("other~derived", 1)]

    whole, probed = domain.ranges(pairs, held, [1.0, 0.0], probes=1, scan_rows=1_000)

    assert whole == [(SHADOW, 0), (SHADOW, 2), ("other~derived", 1)]
    # The set's fresh tier and its nearest cluster, within its own set.
    assert probed == [(SHADOW, 1, 0), (SHADOW, 1, 10)]
    # The probes the build settled on, when more than asked.
    held[SHADOW] = domain.ShadowClusters(4, held[SHADOW].by_set, probes=2)
    _whole, probed = domain.ranges(pairs, held, [1.0, 0.0], probes=1, scan_rows=1_000)
    assert probed == [(SHADOW, 1, 0), (SHADOW, 1, 10), (SHADOW, 1, 11)]
    # A reader holding no clustered set reads no cluster.
    assert domain.ranges([(SHADOW, 0)], held, [1.0, 0.0], probes=1, scan_rows=1) == (
        [(SHADOW, 0)],
        [],
    )


def test_a_read_takes_a_set_s_emptied_clusters_and_clamps_its_probes() -> None:
    """A cluster a training left empty, a zero centroid, is read beside the fresh tier and
    is no probe; the probes are cut once the fresh tier and their rows pass the scan
    threshold, the nearest always kept."""
    runs = [domain.SetRun(1, 10, 13)]
    ids = np.arange(10, 14, dtype=np.uint32)
    matrix = np.asarray([[1.0, 0.0], [0.8, 0.6], [0.0, 0.0], [0.0, 1.0]], dtype=np.float32)
    rows = {10: 40, 11: 40, 12: 0, 13: 40}
    held = {
        SHADOW: domain.ShadowClusters(4, domain.by_set(4, ids, matrix, rows, runs, fresh={1: 5}))
    }
    assert held[SHADOW].by_set[1].empty == (12,)

    _whole, probed = domain.ranges([(SHADOW, 1)], held, [1.0, 0.0], probes=3, scan_rows=1_000)
    assert [c for _ns, _s, c in probed] == [0, 12, 10, 11, 13]

    _whole, cut = domain.ranges([(SHADOW, 1)], held, [1.0, 0.0], probes=3, scan_rows=50)
    assert [c for _ns, _s, c in cut] == [0, 12, 10]


def test_the_ranges_term_reads_a_set_s_clusters_beside_the_whole_pairs() -> None:
    params: dict[str, Any] = {}
    term = copy_repo.shadow_ranges_sql(
        [(SHADOW, 0)], [], params, clusters=[(SHADOW, 1, 0), (SHADOW, 1, 10)]
    )
    assert "(namespace, set_id, cid) IN" in term
    assert " OR " in term
    assert [(SHADOW, 1, 0), (SHADOW, 1, 10)] in params.values()
    assert copy_repo.shadow_ranges_sql([], [], {}) == ""


def test_every_clustered_set_is_sampled_for_the_recall_check() -> None:
    runs = [domain.SetRun(1, 1, 4), domain.SetRun(2, 5, 6), domain.SetRun(3, 7, 8)]
    shares = domain.sample_shares(runs, {1: 98_000, 2: 1_000, 3: 1_000}, 30)
    assert set(shares) == {1, 2, 3}
    assert min(shares.values()) >= 1 and sum(shares.values()) <= 30
    assert shares[1] > shares[2]
    assert domain.sample_shares(runs, {}, 30) == {}


def test_more_clustered_sets_than_the_sample_give_one_each_of_the_largest() -> None:
    """The check reads `total` vectors at most: past that many sets, the largest give
    one each, the lower set id on a tie."""
    runs = [domain.SetRun(s, 10 * s, 10 * s + 1) for s in range(1, 6)]
    sizes = {1: 500, 2: 900, 3: 700, 4: 900, 5: 100}
    assert domain.sample_shares(runs, sizes, 3) == {2: 1, 3: 1, 4: 1}
    assert domain.sample_shares(runs, sizes, 0) == {}


def _sized(*sizes: int) -> ivf.Centroids:
    """Clusters 1 on of the given rows each, with an empty fresh tier."""
    return ivf.Centroids(
        generation=7,
        matrix=np.eye(len(sizes), 4, dtype=np.float32),
        ids=np.arange(1, len(sizes) + 1, dtype=np.uint32),
        sizes={0: 0, **dict(enumerate(sizes, start=1))},
        band=0,
    )


def test_a_recall_check_reads_again_only_the_sets_doubled_probes_widen() -> None:
    """A set whose read twice the probes widens short of the clamp is read again; one
    the clamp would cut, one whose probes already cover every cluster, and one not
    clustered are not."""
    clusters = domain.ShadowClusters(
        7, {1: _sized(10, 10, 10, 10), 2: _sized(60, 60, 60), 3: _sized(10, 10)}
    )
    assert domain.widened(clusters, [1, 2, 3, 4], 2, 100) == {1}
    assert domain.widened(clusters, [2, 3, 4], 2, 100) == set()


def test_the_hourly_look_names_the_sets_grown_and_outgrown_since_the_build() -> None:
    """A set the plan clusters now that no run takes has grown; a clustered set whose
    fresh tier holds more rows than its clusters, or leaves the clamp fewer probes than
    it left the recall check's read beside the fresh tier that read found, has outgrown
    them. Each list is sorted."""
    planned = [domain.SetRun(4, 1, 2), domain.SetRun(1, 3, 4), domain.SetRun(2, 5, 6)]
    sizes = {
        1: {3: 40, 4: 40, 0: 10},  # within both
        2: {5: 30, 6: 30, 0: 70},  # a fresh tier past its clusters' rows
        3: {7: 40, 8: 40, 0: 30},  # one probe kept where the check's read kept two
    }
    rows = domain.rows_by_set(sizes)
    checked = {1: 10, 3: 0}

    grown, outgrown = domain.outgrown_sets(
        planned, {3, 2, 1}, sizes, rows, checked, probes=2, scan_rows=100
    )

    assert (grown, outgrown) == ([4], [2, 3])
    assert domain.outgrown_sets(
        planned[1:2], {1}, sizes, rows, checked, probes=2, scan_rows=100
    ) == ([], [])


# --- The read: the clusters a search routes a shadow's label sets by ---


class _Served:
    """The org's cached state and the target's `generation` row and centroids that
    `shadow_clusters.serving` reads, with each load it made."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, method: str, named: str) -> None:
        self.values = {
            (TARGET, methods.SHADOW_METHOD_SLOT): method,
            (TARGET, methods.SHADOW_GENERATION_SLOT): named,
        }
        self.loads = 0
        self.fails = False
        # The `generation` row's value read now, and the build row's detail.
        self.now = named
        self.built: dict[str, Any] = {}
        shadow_routers.reset_cache()
        patch = monkeypatch.setattr
        patch(app.index_state, "slot_values", self.slot_values)
        patch(app.index_state, "read_slots", self.read_slots)
        patch(vector_centroids, "read_generation", self.read_generation)
        patch(settings, "vector_ivf_probes", 1)
        patch(thresholds, "scan_rows", lambda cls: 1_000)

    async def slot_values(self, spec: Any, org: str) -> Any:
        return app.index_state.SlotValues(self.values)

    async def read_slots(self, spec: Any, slots: Sequence[str], **_: Any) -> list[dict[str, Any]]:
        held = {
            methods.SHADOW_GENERATION_SLOT: {
                "value": self.now,
                "detail": {domain.SETS: [[1, 10, 11]], domain.FRESH: [[1, 3]]},
            },
            methods.SHADOW_BUILD_SLOT: {"value": vi.READY, "detail": self.built},
        }
        return [{"slot": slot, **held[slot]} for slot in slots]

    async def read_generation(self, *a: Any, **kw: Any) -> vector_centroids.Generation | None:
        self.loads += 1
        if self.fails:
            raise ConnectionError("store unread")
        return _generation(10, 11)


PAIRS = [(SHADOW, 0), (SHADOW, 1), (SHADOW, 2)]


async def test_a_search_routes_each_clustered_set_by_the_generation_its_row_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    served = _Served(monkeypatch, method=vi.IVF, named=methods.generation_value(4, "ab"))

    whole, probed = await app.routed(ORG, PAIRS, [1.0, 0.0], model=MODEL)

    assert whole == [(SHADOW, 0), (SHADOW, 2)]
    assert {(ns, s) for ns, s, _c in probed} == {(SHADOW, 1)} and (SHADOW, 1, 0) in probed
    # Loaded once for the row's value.
    await app.routed(ORG, PAIRS, [1.0, 0.0], model=MODEL)
    assert served.loads == 1


@pytest.mark.parametrize("case", ["exact", "no_generation", "unread", "switched_off", "moved"])
async def test_a_search_reads_a_shadow_s_sets_whole_without_clusters_it_can_route_by(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A method other than `ivf`, a row that names no generation, centroids that cannot
    be read, every index turned off, or a row that holds another value now than the
    org's cached state (read behind it, or moved on since): every pair is read whole, and
    no generation is loaded under a value its row does not hold."""
    named = "" if case == "no_generation" else methods.generation_value(4, "ab")
    served = _Served(monkeypatch, method="exact" if case == "exact" else vi.IVF, named=named)
    served.fails = case == "unread"
    if case == "moved":
        served.now = methods.generation_value(3, "cd")
    monkeypatch.setattr(app.budget, "switched_off", lambda: case == "switched_off")

    assert await app.routed(ORG, PAIRS, [1.0, 0.0], model=MODEL) == (PAIRS, [])
    assert served.loads == (1 if case == "unread" else 0)


async def test_a_search_clamps_by_the_fresh_tier_the_build_row_counted_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hourly look counts each set's fresh tier again into the build row: a load takes
    that count while the build row is of the serving generation, else the serve's."""
    served = _Served(monkeypatch, method=vi.IVF, named=methods.generation_value(4, "ab"))
    served.built = {"generation": 4, domain.FRESH: [[1, 50]]}

    held = await app.serving(ORG, [SHADOW], model=MODEL)

    assert held[SHADOW].by_set[1].sizes[0] == 50
    record = {domain.FRESH: [[1, 3]]}
    assert domain.fresh_rows(record, served.built, 4) == {1: 50}
    # A build row of another generation, or one that counted none, such as a queued
    # rebuild's, leaves the serve's count.
    assert domain.fresh_rows(record, {"generation": 5, domain.FRESH: [[1, 50]]}, 4) == {1: 3}
    assert domain.fresh_rows(record, {vi.LIMIT: VECTOR_ORG_BUILDS_SETTING}, 4) == {1: 3}


@pytest.mark.parametrize("asks", ["brute_force", "filter", "routed"])
async def test_a_search_with_brute_force_or_a_filter_routes_no_shadow(
    monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    """Brute force reads every row, and a filter could leave the probed clusters short
    of the page: both read a shadow's sets whole."""
    asked: list[list[tuple[str, int]]] = []

    async def common_where(q: Any, **_: Any) -> tuple[list[str], dict[str, Any]]:
        return [], {}

    async def scope(org: str, namespaces: Any) -> Any:
        return types.SimpleNamespace(shadows={SHADOW: (1,)}, capped=False)

    async def routed(org: str, pairs: Any, vector: Any, *, model: str) -> Any:
        asked.append(list(pairs))
        return [(SHADOW, 0)], [(SHADOW, 1, 0), (SHADOW, 1, 10)]

    monkeypatch.setattr(search, "_common_where", common_where)
    monkeypatch.setattr(search.label_scope, "scope", scope)
    monkeypatch.setattr(search.label_scope, "reads_shadows", lambda scope, namespaces: True)
    monkeypatch.setattr(
        search.access_sets, "shadow_ranges", lambda *a, **kw: ([(SHADOW, 0), (SHADOW, 1)], [])
    )
    monkeypatch.setattr(search.shadow_clusters, "routed", routed)
    q = search.HybridSearchQuery(
        org=ORG,
        namespaces=(TARGET,),
        embedding_model=MODEL,
        query_vec=[1.0, 0.0],
        top_k=10,
        brute_force=asks == "brute_force",
        tags=["a"] if asks == "filter" else [],
    )
    params: dict[str, Any] = {}

    where, _keyed = await search._copy_where(q, params, shadows_only=True)

    if asks == "routed":
        assert asked == [[(SHADOW, 0), (SHADOW, 1)]]
        assert [(SHADOW, 1, 0), (SHADOW, 1, 10)] in params.values()
    else:
        assert asked == [] and "(namespace, set_id, cid)" not in " ".join(where)


class _Copy:
    """The shadow's copy a recall check reads: each set's sampled rows, an exact answer
    per vector, and a clustered answer that holds the exact one only once enough
    clusters are probed."""

    def __init__(self, needs: int, *, sampled: int = 1) -> None:
        self.needs = needs
        self.sampled = sampled
        self.samples = 0
        self.exact_reads: list[tuple[list[tuple[str, int]], bool]] = []
        self.routed: list[tuple[list[tuple[str, int]], list[tuple[str, int, int]]]] = []

    def rows(self, set_id: int) -> list[Any]:
        return [((f"u{set_id}", i, 1), [1.0, 0.0]) for i in range(self.sampled)]

    async def sample(self, org: str, shadow: str, *, set_id: int, **_: Any) -> list[Any]:
        self.samples += 1
        return self.rows(set_id)

    async def vectors(
        self, org: str, shadow: str, *, keys: Sequence[copy_repo.SetKey], **_: Any
    ) -> dict[copy_repo.SetKey, list[float]]:
        held = {(s, *key): v for s in (1, 2) for key, v in self.rows(s)}
        return {k: held[k] for k in keys if k in held}

    async def nearest(
        self,
        org: str,
        shadow: str,
        *,
        pairs: list[tuple[str, int]],
        clusters: Sequence[tuple[str, int, int]] = (),
        exact: bool = False,
        **_: Any,
    ) -> dict[copy_repo.Key, float]:
        own = {("u1", 0, 1): 0.0}
        neighbours = {(f"n{i}", 0, 1): 0.1 + i / 100 for i in range(vi.RECALL_NEIGHBOURS)}
        if exact:
            self.exact_reads.append((pairs, exact))
            return own | neighbours
        self.routed.append((pairs, list(clusters)))
        probed = sum(1 for _ns, _s, c in clusters if c)
        return own | (neighbours if probed >= self.needs else {})


def _clusters() -> tuple[domain.ShadowClusters, list[domain.SetRun]]:
    runs = [domain.SetRun(1, 10, 13)]
    ids = np.arange(10, 14, dtype=np.uint32)
    matrix = _unit([1, 0], [0.9, 0.1], [0.1, 0.9], [0, 1])
    sizes = dict.fromkeys(range(10, 14), 10)
    return domain.ShadowClusters(5, domain.by_set(5, ids, matrix, sizes, runs)), runs


def _recall_copy(monkeypatch: pytest.MonkeyPatch, copy: _Copy) -> None:
    monkeypatch.setattr(settings, "vector_ivf_probes", 1)
    monkeypatch.setattr(copy_repo, "set_recall_sample", copy.sample)
    monkeypatch.setattr(copy_repo, "set_recall_vectors", copy.vectors)
    monkeypatch.setattr(copy_repo, "shadow_nearest", copy.nearest)


@pytest.mark.parametrize(("needs", "verdict", "probes"), [(1, "passed", 1), (4, "passed", 4)])
async def test_the_recall_check_widens_its_probes_until_the_floor(
    monkeypatch: pytest.MonkeyPatch, needs: int, verdict: str, probes: int
) -> None:
    """The exact side reads the rows the label predicate gives a reader of the set (set
    0 and the set) at full precision; the clustered side reads set 0 whole and the set
    within its probed clusters; the sampled row is no neighbour of its own."""
    copy = _Copy(needs)
    _recall_copy(monkeypatch, copy)
    clusters, runs = _clusters()

    checked = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", detail={}, spent=lambda: False
    )

    assert (checked.verdict, checked.probes, checked.recall) == (verdict, probes, 1.0)
    assert copy.exact_reads == [([(SHADOW, 0), (SHADOW, 1)], True)]
    for pairs, probed in copy.routed:
        assert pairs == [(SHADOW, 0)]
        assert {(ns, s) for ns, s, _c in probed} == {(SHADOW, 1)}
        assert (SHADOW, 1, 0) in probed


async def test_the_recall_check_fails_once_its_probes_widen_no_set_s_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = _Copy(needs=99)
    _recall_copy(monkeypatch, copy)
    clusters, runs = _clusters()

    checked = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", detail={}, spent=lambda: False
    )

    assert (checked.verdict, checked.probes, checked.recall) == (vi.FAILED, 4, 0.0)
    spent = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", detail={}, spent=lambda: True
    )
    assert spent.verdict == vector_ivf_build.SPENT


async def test_the_recall_check_reads_again_only_the_sets_its_probes_widen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Set 2's two clusters pass the scan threshold together, so the clamp holds its read
    at one probe and its sample is read once; set 1's four small clusters widen up to
    four probes, where no set widens and the check fails."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 25)
    copy = _Copy(needs=99)
    _recall_copy(monkeypatch, copy)
    runs = [domain.SetRun(1, 10, 13), domain.SetRun(2, 14, 15)]
    ids = np.arange(10, 16, dtype=np.uint32)
    matrix = _unit([1, 0], [0.9, 0.1], [0.1, 0.9], [0, 1], [1, 0], [0, 1])
    sizes = {**dict.fromkeys(range(10, 14), 5), 14: 20, 15: 20}
    clusters = domain.ShadowClusters(5, domain.by_set(5, ids, matrix, sizes, runs))

    checked = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 20, 2: 40}, model="m", detail={}, spent=lambda: False
    )

    assert (checked.verdict, checked.probes) == (vi.FAILED, 4)
    reads = Counter(probed[0][1] for _pairs, probed in copy.routed)
    assert reads == {1: 3, 2: 1}


async def test_a_recall_check_the_budget_cut_goes_on_from_its_kept_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check cut after its first exact scan keeps its sample and that scan in the
    build row's detail; the next pass reads the sampled vectors again by key and scans
    only the rest."""
    copy = _Copy(needs=1, sampled=2)
    _recall_copy(monkeypatch, copy)
    clusters, runs = _clusters()
    calls = iter([False, True])
    detail: dict[str, Any] = {}

    cut = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", detail=detail, spent=lambda: next(calls)
    )

    assert cut.verdict == vector_ivf_build.SPENT and cut.recall is None
    kept = detail[vector_ivf_build.RECALL_REFERENCE]
    assert kept["keys"] == [["u1", 0, 1], ["u1", 1, 1]] and kept["sets"] == [1, 1]
    assert len(kept["exact"]) == 1 and len(copy.exact_reads) == 1

    done = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", detail=detail, spent=lambda: False
    )

    assert done.verdict == vector_ivf_build.PASSED
    assert copy.samples == 1 and len(copy.exact_reads) == 2
    assert len(detail[vector_ivf_build.RECALL_REFERENCE]["exact"]) == 2


class _State:
    """The state rows `read_slots` answers and `write_slot` records."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.read: list[tuple[list[str], str | None]] = []
        self.written: list[tuple[str, str, str, str]] = []

    async def read_slots(
        self,
        spec: Any,
        slots: Sequence[str],
        *,
        org: str | None = None,
        namespace: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        self.read.append((list(slots), namespace))
        return [r for r in self.rows if r["slot"] in slots and namespace in (None, r["namespace"])]

    async def write_slot(
        self, spec: Any, org: str, namespace: str, slot: str, value: str, **kw: Any
    ) -> None:
        self.written.append((namespace, slot, value, str(kw.get("detail"))))


async def test_a_shadows_recentre_row_is_its_targets_scope_derived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete outside the lease records a shadow's clusters on its target's row, as no
    state row is written under a shadow's name, and `due` names the shadow again."""
    state = _State(
        [
            {
                "namespace": TARGET,
                "slot": methods.SHADOW_RECENTRE_SLOT,
                "value": "1",
                "detail": {"seq": 2, "clusters": [[11, 2]]},
            },
            {
                "namespace": TARGET,
                "slot": methods.RECENTRE_SLOT,
                "value": "1",
                "detail": {"seq": 1, "clusters": [[4, 1]]},
            },
        ]
    )
    monkeypatch.setattr(vector_recentre.index_state, "read_slots", state.read_slots)
    monkeypatch.setattr(vector_recentre.index_state, "write_slot", state.write_slot)

    assert await vector_recentre.due_in("acme", SHADOW) == vector_recentre.Due(2, {11: 2})
    assert state.read[-1] == ([methods.SHADOW_RECENTRE_SLOT], TARGET)
    assert await vector_recentre.due("acme") == {
        SHADOW: vector_recentre.Due(2, {11: 2}),
        TARGET: vector_recentre.Due(1, {4: 1}),
    }
    await vector_recentre._write("acme", SHADOW, 3, {11: 3})
    assert state.written[-1][:2] == (TARGET, methods.SHADOW_RECENTRE_SLOT)


@pytest.mark.parametrize("wait_s", [0.0, 7.5])
async def test_an_erasure_drops_a_shadows_clusters_under_its_target(
    monkeypatch: pytest.MonkeyPatch, wait_s: float
) -> None:
    """Under the lease, the erasure first waits out the fill limit since the newest start
    the build stamped on its target's build row, so a batch or centroid write a stopped
    pass left in flight has ended before anything is dropped; then the target's
    `generation/documents/derived` row names none and every centroid of the scope goes,
    of any generation; nothing is written under the shadow's name."""
    state = _State(
        [
            {
                "namespace": TARGET,
                "slot": methods.SHADOW_GENERATION_SLOT,
                "value": "4:ab",
                "detail": {"sets": [[1, 10, 11]]},
            }
        ]
    )
    deleted: list[tuple[str, str, str, int]] = []
    order: list[tuple[Any, ...]] = []

    async def fill_wait(wait: Any, org: str, namespaces: Sequence[str]) -> float:
        order.append(("stamps", *namespaces, wait.slot))
        return wait_s

    async def sleep(seconds: float) -> None:
        order.append(("slept", seconds, len(state.written), len(deleted)))

    async def span(org: str, namespace: str, cls: str, scope: str) -> tuple[int, int]:
        return (3, 4)

    async def delete_other(
        org: str, namespace: str, cls: str, scope: str, *, generation: int
    ) -> None:
        deleted.append((namespace, cls, scope, generation))

    monkeypatch.setattr(vector_ivf_maintenance.index_state, "slot_fill_wait_seconds", fill_wait)
    monkeypatch.setattr(vector_ivf_maintenance.index_state, "read_slots", state.read_slots)
    monkeypatch.setattr(vector_ivf_maintenance.index_state, "write_slot", state.write_slot)
    monkeypatch.setattr(vector_ivf_maintenance.vector_centroids, "generation_span", span)
    monkeypatch.setattr(
        vector_ivf_maintenance.vector_centroids, "delete_other_generations", delete_other
    )

    await vector_ivf_maintenance.drop_shadow_clusters("acme", SHADOW, sleep=sleep)

    slept = [("slept", wait_s, 0, 0)] if wait_s else []
    assert order == [("stamps", TARGET, methods.SHADOW_BUILD_SLOT), *slept]
    assert state.written == [(TARGET, methods.SHADOW_GENERATION_SLOT, "", "{}")]
    assert deleted == [(TARGET, "documents", DERIVED_SCOPE, 0)]


async def test_a_reverify_drops_a_shadows_clusters_before_its_rows_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`loom erasure-re-verify --resume` of a shadow that holds a row the saga left drops
    the clusters its target holds, which may be means of those rows, then deletes them."""
    calls: list[tuple[Any, ...]] = []

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        yield True

    async def drop(org: str, shadow: str) -> None:
        calls.append(("drop", shadow))

    async def delete(namespace: str, model: str) -> int:
        calls.append(("delete", namespace, model))
        return 1

    monkeypatch.setattr(vector_ivf_maintenance, "clusters_lease", lease)
    monkeypatch.setattr(vector_ivf_maintenance, "drop_shadow_clusters", drop)

    ended = await vector_ivf_maintenance._reverify_in(
        "acme",
        SHADOW,
        ["m"],
        None,
        whole=None,
        left=copy_vectors.CopyRows("1", {}),
        delete=delete,
        since_ms=0,
    )

    assert ended is True
    assert calls == [("drop", SHADOW), ("delete", SHADOW, "m")]


async def test_a_user_erasure_takes_the_clustered_shadows_where_the_user_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shadow whose build is under way, or whose target's row names a generation, is
    building or serving by its target's rows of the scope `derived`."""
    rows = [
        {"namespace": "a", "slot": methods.SHADOW_BUILD_SLOT, "value": vi.CLUSTERING},
        {"namespace": "b", "slot": methods.SHADOW_GENERATION_SLOT, "value": "3:cd"},
        {"namespace": "c", "slot": methods.SHADOW_GENERATION_SLOT, "value": ""},
        {"namespace": "d", "slot": methods.SHADOW_BUILD_SLOT, "value": vi.READY},
    ]
    asked: list[list[str]] = []

    async def with_documents_of(org: str, user_id: str, names: list[str]) -> list[str]:
        asked.append(names)
        return names

    monkeypatch.setattr(saga_steps.memory_steps, "with_documents_of", with_documents_of)

    building, serving = await saga_steps._clustered_of("acme", "u", ([], rows))

    assert building == [naming.shadow_of("a")]
    assert serving == [naming.shadow_of("b")]


# --- The build's turns over a fake state, store and copy ---

ORG = "acme"
MODEL = "m"
# The fake state store's clock: each write stamps a second later than the one before.
CLOCK = datetime(2030, 1, 1, tzinfo=UTC)


class _World:
    """The target's rows of the scope `derived`, the scope's centroids and the shadow's
    copy, as a build's turn reads and writes them, with what it wrote and, in order, each
    stamp of a fill start on a row (`stamp`), batch of moved copy rows (`batch`) and
    write of centroids (`centroids`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **rows: dict[str, Any]) -> None:
        self.rows: dict[str, dict[str, Any]] = {
            methods.SHADOW_METHOD_SLOT: {"value": vi.IVF, "detail": {}, "age_ms": 0},
            **{slot: dict(row) for slot, row in rows.items()},
        }
        self.writes: list[tuple[str, str, dict[str, Any], tuple[str, ...]]] = []
        self.events: list[str] = []
        self.generations: dict[int, vector_centroids.Generation] = {}
        self.deleted: list[tuple[str, int, int]] = []
        self.failed: list[tuple[str, str]] = []
        self.sizes: dict[int, dict[int, int]] = {}
        self.copy: list[dict[str, Any]] = []
        self.reads: list[tuple[int, tuple[int, int], bool]] = []
        self.moved: list[tuple[tuple[int, ...], list[copy_repo.RewriteKey]]] = []
        self.unapplied = 0
        self.settled: list[vector_recentre.Due] = []
        self.due = vector_recentre.Due()
        patch = monkeypatch.setattr
        patch(app.index_state, "write_slot", self.write_slot)
        patch(app.index_state, "read_slots", self.read_slots)
        patch(app.index_state, "slot_values", self.slot_values)
        patch(shadow_copy, "filled", self.filled)
        patch(vector_ivf_maintenance, "clusters_lease", self.lease)
        patch(vector_ivf_maintenance, "rewrite_batch", self.rewrite_batch)
        patch(vector_centroids, "has_generation", self.has_generation)
        patch(vector_centroids, "latest_generation", self.latest_generation)
        patch(vector_centroids, "read_generation", self.read_generation)
        patch(vector_centroids, "write_generation", self.write_generation)
        patch(vector_centroids, "generation_span", self.generation_span)
        patch(vector_centroids, "delete_generations_below", self.delete_below)
        patch(vector_centroids, "delete_other_generations", self.delete_other)
        patch(copy_repo, "set_sizes", self.set_sizes)
        patch(copy_repo, "rewrites_unapplied", self.rewrites_unapplied)
        patch(copy_repo, "rewrite_rows", self.rewrite_rows)
        patch(copy_repo, "clustered_models", self.clustered_models)
        patch(copy_repo, "delete_rewritten", self.delete_rewritten)
        patch(copy_repo, "sample_clusters", self.sample_clusters)
        patch(copy_repo, "cluster_sizes", self.cluster_sizes)
        patch(vector_recentre, "due_in", self.due_in)
        patch(vector_recentre, "settle", self.settle)
        patch(build, "record_failed", lambda table, reason: self.failed.append((table, reason)))

    def env(self, *, budget_left: float = 3600.0, flights: Any = None) -> app.Pass:
        """A pass that has `budget_left` seconds of its budget left, whose reader
        answers `flights` as the builds in flight (none by default)."""
        started = time.monotonic() - build.PASS_BUDGET_SECONDS + budget_left
        held = flights or budget.Flights()

        async def read() -> budget.Flights:
            return held

        return app.Pass(
            model=MODEL,
            dim=2,
            slots={(ORG, TARGET, slot): row for slot, row in self.rows.items()},
            states={},
            started=started + vector_ivf_maintenance.UPKEEP_SECONDS,
            flights=read,
        )

    async def turn(self, **kw: Any) -> str:
        return await app.turn(self.env(**kw), ORG, TARGET)

    def written(self, slot: str) -> list[tuple[str, dict[str, Any]]]:
        return [(value, detail) for s, value, detail, _ in self.writes if s == slot]

    async def write_slot(
        self, spec: Any, org: str, namespace: str, slot: str, value: str, **kw: Any
    ) -> None:
        """Each write recorded with the detail its writer gave, and the row stored in the
        layers of `state.write_layered_sql`: the times `keep` names as the row held them,
        that detail, then the clock's time under each key of `stamp`."""
        assert namespace == TARGET, "no state row is written under a shadow's name"
        detail = json.loads(kw.get("detail") or "{}")
        stamp = tuple(kw.get("stamp") or ())
        self.writes.append((slot, value, detail, stamp))
        if vi.FILL_STARTED_AT in stamp:
            self.events.append("stamp")
        held = (self.rows.get(slot) or {}).get("detail") or {}
        kept = {k: held[k] for k in kw.get("keep") or () if held.get(k)}
        now = vi.stamp_text(CLOCK + timedelta(seconds=len(self.writes)))
        stored = kept | detail | dict.fromkeys(stamp, now)
        self.rows[slot] = {"value": value, "detail": stored, "age_ms": 0}

    async def read_slots(
        self, spec: Any, slots: Sequence[str], *, org: str = ORG, namespace: str = TARGET
    ) -> list[dict[str, Any]]:
        return [
            {"org": org, "namespace": namespace, "slot": s, **self.rows[s]}
            for s in slots
            if s in self.rows
        ]

    async def slot_values(self, spec: Any, org: str) -> object:
        return object()

    async def filled(self, org: str, values: Any, targets: Any, *, model: str) -> set[str]:
        return set(targets)

    @contextlib.asynccontextmanager
    async def lease(self, org: str, namespace: str, *, wait_s: float = 0.0) -> AsyncIterator[bool]:
        assert namespace == SHADOW
        yield True

    async def has_generation(self, org: str, ns: str, cls: str, scope: str, g: int) -> bool:
        return g in self.generations

    async def latest_generation(self, org: str, ns: str, cls: str, scope: str) -> int:
        return max(self.generations, default=0)

    async def read_generation(
        self, org: str, ns: str, cls: str, scope: str, *, model: str, generation: int
    ) -> vector_centroids.Generation | None:
        assert (ns, scope) == (TARGET, DERIVED_SCOPE)
        return self.generations.get(generation)

    async def write_generation(
        self,
        org: str,
        ns: str,
        cls: str,
        scope: str,
        *,
        model: str,
        generation: int,
        ids: np.ndarray,
        matrix: np.ndarray,
        rows: Sequence[int],
        seed: int,
    ) -> None:
        assert (ns, scope) == (TARGET, DERIVED_SCOPE)
        self.events.append("centroids")
        held = {int(c): int(n) for c, n in zip(ids, rows, strict=True)}
        self.generations[generation] = vector_centroids.Generation(
            np.asarray(ids, dtype=np.uint32), np.asarray(matrix, dtype=np.float32), held
        )

    async def generation_span(self, org: str, ns: str, cls: str, scope: str) -> tuple[int, int]:
        return (min(self.generations), max(self.generations)) if self.generations else (0, 0)

    async def delete_below(
        self, org: str, ns: str, cls: str, scope: str, *, generation: int, keep: int
    ) -> None:
        self.deleted.append(("below", generation, keep))
        for g in [g for g in self.generations if g < generation and g != keep]:
            del self.generations[g]

    async def delete_other(
        self, org: str, ns: str, cls: str, scope: str, *, generation: int
    ) -> None:
        self.deleted.append(("other", generation, 0))
        self.generations = {g: c for g, c in self.generations.items() if g == generation}

    async def set_sizes(self, org: str, shadow: str, *, model: str) -> dict[int, dict[int, int]]:
        return self.sizes

    async def rewrites_unapplied(self, org: str, namespace: str) -> int:
        return self.unapplied

    async def rewrite_rows(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        ids: tuple[int, int],
        after: copy_repo.RewriteKey,
        rows: int,
        within_set: bool = False,
    ) -> list[dict[str, Any]]:
        self.reads.append((after[0], ids, within_set))
        found = [
            r
            for r in self.copy
            if (r["set_id"] == after[0] or not within_set)
            and not ids[0] <= r["cid"] <= ids[1]
            and copy_repo.copy_key(r) > after
        ]
        return sorted(found, key=copy_repo.copy_key)[:rows]

    async def clustered_models(self, org: str, shadow: str) -> list[str]:
        return [MODEL] if any(r["cid"] for r in self.copy) else []

    async def rewrite_batch(
        self,
        org: str,
        namespace: str,
        *,
        cents: ivf.Centroids | None,
        rows: list[dict[str, Any]],
        **_: Any,
    ) -> list[copy_repo.RewriteKey]:
        """Each row under its nearest cluster of `cents`, or in the fresh tier with none;
        its former row's delete, applied at once."""
        keys = [copy_repo.copy_key(r) for r in rows]
        self.events.append("batch")
        self.moved.append((() if cents is None else tuple(int(c) for c in cents.ids), keys))
        cids = (
            [0] * len(rows)
            if cents is None
            else ivf.assign_rows([r["embedding"] for r in rows], cents)
        )
        for r, cid in zip(rows, cids, strict=True):
            r["cid"] = int(cid)
        return keys

    async def delete_rewritten(self, org: str, namespace: str, **_: Any) -> None:
        return None

    async def sample_clusters(
        self, org: str, shadow: str, *, model: str, dim: int, ids: tuple[int, int], **_: Any
    ) -> tuple[np.ndarray, np.ndarray]:
        held = [r for r in self.copy if ids[0] <= r["cid"] <= ids[1]]
        vectors = np.asarray([r["embedding"] for r in held], dtype=np.float32)
        return vectors.reshape(len(held), dim), np.asarray([r["cid"] for r in held], np.uint32)

    async def cluster_sizes(self, org: str, shadow: str, *, model: str) -> dict[int, int]:
        out: dict[int, int] = {}
        for r in self.copy:
            out[r["cid"]] = out.get(r["cid"], 0) + 1
        return out

    async def due_in(self, org: str, shadow: str) -> vector_recentre.Due:
        return self.due

    async def settle(self, org: str, shadow: str, due: vector_recentre.Due) -> None:
        self.settled.append(due)


def _build(value: str, *, age_ms: int = 0, **detail: Any) -> dict[str, Any]:
    return {
        "value": value,
        "detail": {"method": vi.IVF, "model": MODEL, **detail},
        "age_ms": age_ms,
    }


def _named(generation: int, *, age_ms: int = 0, **detail: Any) -> dict[str, Any]:
    value = methods.generation_value(generation, "ab") if generation else ""
    return {"value": value, "detail": detail, "age_ms": age_ms}


def _generation(*ids: int) -> vector_centroids.Generation:
    matrix = _unit(*([1.0, float(i)] for i in range(len(ids))))
    return vector_centroids.Generation(np.asarray(ids, np.uint32), matrix, dict.fromkeys(ids, 5))


UNREAD_MS = build.unread_after_ms()
SETS = [[1, 10, 11], [3, 12, 13]]


def _row(set_id: int, uri: str, vector: list[float], *, cid: int = 0) -> dict[str, Any]:
    return {
        "set_id": set_id,
        "cid": cid,
        "source_uri": uri,
        "chunk_idx": 0,
        "doc_version": 1,
        "embedding": vector,
    }


async def test_a_method_off_ivf_names_no_generation_then_drops_the_clusters_once_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once no read can route by the generation it named, every clustered row moves back
    into the fresh tier, then, once ClickHouse applied those deletes, every centroid goes
    and the build row is emptied: a build that knows no shadow finds no clustered row."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_METHOD_SLOT: {"value": "exact", "detail": {}, "age_ms": 0},
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, generation=4, sets=SETS),
            methods.SHADOW_GENERATION_SLOT: _named(4, sets=SETS),
        },
    )
    world.generations = {3: _generation(10), 4: _generation(10, 11)}
    world.copy = [
        _row(0, "a", [1.0, 0.0]),
        _row(1, "b", [1.0, 0.1], cid=10),
        _row(3, "c", [0.1, 1.0], cid=13),
    ]

    assert await world.turn() == "retiring"
    assert world.written(methods.SHADOW_GENERATION_SLOT) == [("", {})]
    # Until no read can route by the generation it named, nothing moves or is deleted.
    assert await world.turn() == "retiring"
    assert world.generations and not world.deleted and not world.moved

    world.rows[methods.SHADOW_GENERATION_SLOT]["age_ms"] = UNREAD_MS
    assert await world.turn() == "retiring"
    assert world.moved == [((), [(1, 10, "b", 0, 1), (3, 13, "c", 0, 1)])]
    assert all(r["cid"] == 0 for r in world.copy)
    # Every set's clustered rows, from the first key on, then past the last moved.
    assert world.reads == [(0, (0, 0), False), (3, (0, 0), False)]
    # Each batch, and the read that finds none left, stamps its start on the build row.
    assert world.events == ["stamp", "batch", "stamp"]
    assert {value for value, _detail in world.written(methods.SHADOW_BUILD_SLOT)} == {vi.READY}
    assert world.generations

    # Not while ClickHouse has the deletes of their former rows to apply.
    world.unapplied = 1
    assert await world.turn() == "retiring" and world.generations
    world.unapplied = 0
    assert await world.turn() == "retired"
    assert world.deleted == [("other", 0, 0)] and not world.generations
    assert world.written(methods.SHADOW_BUILD_SLOT)[-1] == ("", {})
    # The emptied row keeps the last batch's start, which an erasure still waits out.
    assert set(world.rows[methods.SHADOW_BUILD_SLOT]["detail"]) == {vi.FILL_STARTED_AT}


async def test_with_every_index_turned_off_a_retire_takes_its_turns_and_no_build_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback waits for the retire, so a budget of 0 stops the builds and not it: a
    target set back to a scan has its clustered rows moved back and its centroids
    deleted, and one whose method is `ivf` takes no turn. A retire takes no build slot,
    so the pass never reads the builds in flight."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_METHOD_SLOT: {"value": "exact", "detail": {}, "age_ms": 0},
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, generation=4, sets=SETS),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    world.generations = {4: _generation(10, 11)}
    world.copy = [_row(0, "a", [1.0, 0.0]), _row(1, "b", [1.0, 0.1], cid=10)]
    monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0)
    _pass_seams(monkeypatch)
    flights, read = _flights_reader()
    after = build.AfterPass([], time.monotonic(), [], flights)
    assert await app.run_once(after) == {"shadow_ivf.retiring": 1}
    assert all(r["cid"] == 0 for r in world.copy)
    assert await app.run_once(after) == {"shadow_ivf.retired": 1}
    assert not world.generations and world.written(methods.SHADOW_BUILD_SLOT)[-1] == ("", {})

    written = len(world.writes)
    world.rows[methods.SHADOW_METHOD_SLOT]["value"] = vi.IVF
    assert await app.run_once(after) == {}
    assert len(world.writes) == written and not read


async def test_a_pass_over_a_ready_shadow_reads_no_builds_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A served shadow's steady state, a ready build younger than the hourly look, takes
    no build slot, so its turn writes nothing and the pass never reads the builds in
    flight."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, generation=4, sets=SETS),
            methods.SHADOW_GENERATION_SLOT: _named(4),
        },
    )
    _pass_seams(monkeypatch)
    flights, read = _flights_reader()
    after = build.AfterPass([], time.monotonic(), [], flights)
    assert await app.run_once(after) == {"shadow_ivf.ready": 1}
    assert not world.writes and not read


async def test_a_build_reads_the_builds_in_flight_when_it_begins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target whose filled copy begins a build reads the builds in flight then, and
    with every slot of its org taken waits `queued`. A failed read is that target's
    error, which leaves its rows as they are, not the whole pass's."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world = _World(monkeypatch)
    _pass_seams(monkeypatch)
    failed = ConnectionError("the builds in flight could not be read")
    flights, read = _flights_reader(failed, _held_by(ORG, 1))
    after = build.AfterPass([], time.monotonic(), [], flights)
    assert await app.run_once(after) == {"shadow_ivf.errors": 1}
    assert not world.writes

    assert await app.run_once(after) == {"shadow_ivf.queued": 1}
    assert world.written(methods.SHADOW_BUILD_SLOT) == [
        (vi.QUEUED, {"method": vi.IVF, vi.LIMIT: VECTOR_ORG_BUILDS_SETTING})
    ]
    assert len(read) == 2


def _pass_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reads `run_once` makes before the turns: every org takes work, the serving
    embedder is `MODEL`, and no process below the migration is live."""

    async def none_below(ch: Any, migration: int) -> tuple[int, bool]:
        return 0, False

    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(app, "get_client", lambda: None)
    monkeypatch.setattr(app, "get_embedder", lambda: types.SimpleNamespace(model_name=MODEL, dim=2))
    monkeypatch.setattr(instances, "read_below", none_below)


def _flights_reader(
    *answers: budget.Flights | Exception,
) -> tuple[build.PassFlights, list[str]]:
    """A pass's reader of the builds in flight, and the list each of its calls appends
    to. The nth call raises or returns the nth of `answers`, the last one after them, and
    no builds in flight without any."""
    read: list[str] = []

    async def flights() -> budget.Flights:
        read.append("flights")
        answer = answers[min(len(read), len(answers)) - 1] if answers else budget.Flights()
        if isinstance(answer, Exception):
            raise answer
        return answer

    return flights, read


async def test_a_build_whose_generation_an_erasure_deleted_trains_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(
                vi.CLUSTERING, phase=vi.PHASE_REWRITE, generation=5, numbered=5, sets=SETS
            ),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )

    assert await world.turn(budget_left=1.0) == vi.CLUSTERING

    value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert value == vi.CLUSTERING
    assert detail == {"method": vi.IVF, "model": MODEL, "phase": vi.PHASE_TRAIN, "numbered": 5}
    assert world.writes[-1][3] == (vi.STARTED_AT,)


async def test_rows_move_only_once_the_generation_row_has_named_none_for_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rebuild of a shadow that serves names no generation first; the training waits
    until no read can route by the one it named."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, model="older", generation=4),
            methods.SHADOW_GENERATION_SLOT: _named(4),
        },
    )
    world.generations = {4: _generation(10, 11)}

    assert await world.turn() == vi.CLUSTERING
    assert [s for s, *_ in world.writes] == [
        methods.SHADOW_GENERATION_SLOT,
        methods.SHADOW_BUILD_SLOT,
    ]
    assert world.written(methods.SHADOW_GENERATION_SLOT) == [("", {})]
    assert world.written(methods.SHADOW_BUILD_SLOT)[-1][1]["phase"] == vi.PHASE_TRAIN

    # Once the row has named none for the hold, the training runs: a shadow with no set
    # past the threshold is ready as one cluster.
    world.rows[methods.SHADOW_GENERATION_SLOT]["age_ms"] = UNREAD_MS
    world.sizes = {0: {0: 3}, 1: {0: 2}}
    assert await world.turn() == vi.READY
    _value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert detail["reason"] == vector_ivf_build.ONE_CLUSTER and "phase" not in detail


async def test_a_rebuild_ready_as_one_cluster_deletes_the_generations_the_shadow_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shadow that served clusters and rebuilds into one cluster keeps none of the
    means of its vectors under its target's scope: once no read can route by them, every
    generation below the one the build numbered is deleted."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, model="older", generation=4, numbered=4),
            methods.SHADOW_GENERATION_SLOT: _named(4),
        },
    )
    world.generations = {4: _generation(10, 11)}
    assert await world.turn() == vi.CLUSTERING
    world.rows[methods.SHADOW_GENERATION_SLOT]["age_ms"] = UNREAD_MS
    world.sizes = {0: {0: 3}, 1: {0: 2}}

    assert await world.turn() == vi.READY
    _value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert detail["reason"] == vector_ivf_build.ONE_CLUSTER and detail["prune"] == 5
    assert await world.turn() == vi.READY and not world.deleted

    world.rows[methods.SHADOW_BUILD_SLOT]["age_ms"] = UNREAD_MS
    assert await world.turn() == vi.READY
    assert world.deleted == [("below", 5, 0)] and not world.generations


def _held_by(org: str, builds: int) -> budget.Flights:
    flights = budget.Flights()
    for _ in range(builds):
        flights.take(org)
    return flights


async def test_a_shadow_build_waits_queued_for_a_slot_of_the_builds_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the org's slots taken the build waits `queued`, written once for each
    setting it waits for and carrying the generations its builds used; once a slot is
    free it begins and takes it. A shadow that serves goes on serving while it waits."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, model="older", generation=4),
            methods.SHADOW_GENERATION_SLOT: _named(4),
        },
    )

    assert await world.turn(flights=_held_by(ORG, 1)) == vi.QUEUED
    assert world.written(methods.SHADOW_BUILD_SLOT) == [
        (vi.QUEUED, {"method": vi.IVF, vi.LIMIT: VECTOR_ORG_BUILDS_SETTING, "numbered": 4})
    ]
    assert world.writes[-1][3] == (vi.QUEUED_AT,)
    assert not world.written(methods.SHADOW_GENERATION_SLOT)
    assert await world.turn(flights=_held_by(ORG, 1)) == vi.QUEUED and len(world.writes) == 1

    flights = _held_by("other", 1)
    assert await world.turn(flights=flights) == vi.CLUSTERING
    assert flights.by_org[ORG] == 1 and flights.total == 2
    _value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert detail["phase"] == vi.PHASE_TRAIN and detail["numbered"] == 4


async def test_a_queued_build_written_again_for_a_changed_wait_keeps_its_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row written when the wait moves from the org's slots to the deployment's is
    stamped nothing, and the store keeps the time its wait began (`vi.QUEUED_AT`), so its
    turn comes where it did."""
    monkeypatch.setattr(settings, "vector_index_builds_in_flight", 2)
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.READY, model="older", generation=4),
            methods.SHADOW_GENERATION_SLOT: _named(4),
        },
    )
    assert await world.turn(flights=_held_by(ORG, 1)) == vi.QUEUED
    queued = dict(world.rows[methods.SHADOW_BUILD_SLOT])
    began = queued["detail"][vi.QUEUED_AT]

    assert await world.turn(flights=_held_by("other", 2)) == vi.QUEUED

    _slot, value, detail, stamp = world.writes[-1]
    assert (value, detail[vi.LIMIT], stamp) == (vi.QUEUED, VECTOR_BUILDS_SETTING, ())
    held = world.rows[methods.SHADOW_BUILD_SLOT]
    assert held["detail"][vi.QUEUED_AT] == began
    assert app._turn_order(held) == app._turn_order(queued)


async def test_a_training_stamps_its_start_before_it_writes_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write of a trained generation follows a stamp of its start on the build row,
    which the row written after it keeps, so an erasure waits the write out. The row
    records the rows of the sets the generation clusters, the base of the rewrite's
    progress, and not those of set 0, which no rewrite moves."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 4)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 2)
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.CLUSTERING, phase=vi.PHASE_TRAIN),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    world.sizes = {0: {0: 5}, 1: {0: 8}}
    vectors = _unit(*([1.0, i / 10] for i in range(4)), *([i / 10, 1.0] for i in range(4)))

    async def sample_set(org: str, shadow: str, **_: Any) -> np.ndarray:
        return vectors

    async def rewrite(t: Any) -> str:
        return vi.CLUSTERING

    monkeypatch.setattr(copy_repo, "sample_set", sample_set)
    monkeypatch.setattr(app, "_rewrite", rewrite)

    assert await world.turn() == vi.CLUSTERING

    assert world.events == ["stamp", "centroids"] and len(world.generations) == 1
    value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert (value, detail["phase"], detail["rows"]) == (vi.CLUSTERING, vi.PHASE_REWRITE, 8)
    assert vi.FILL_STARTED_AT in world.rows[methods.SHADOW_BUILD_SLOT]["detail"]


async def test_a_shadow_build_under_way_keeps_its_slot_when_it_begins_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_builds_in_flight_per_org", 1)
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.CLUSTERING, model="older", phase=vi.PHASE_TRAIN),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    flights = _held_by(ORG, 1)

    assert await world.turn(budget_left=1.0, flights=flights) == vi.CLUSTERING
    assert flights.total == 1
    assert world.written(methods.SHADOW_BUILD_SLOT)[-1][1]["model"] == MODEL


async def test_the_builds_in_flight_count_a_shadow_build_under_way(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every index's pass counts a shadow's build that trains, moves its rows or checks
    them in the slots it holds, as a namespace's: of the orgs that take work only."""
    rows = [
        {"org": "a", "namespace": "t1", "value": vi.CLUSTERING},
        {"org": "a", "namespace": "t2", "value": vi.READY},
        {"org": "b", "namespace": "t3", "value": vi.VERIFYING},
        {"org": "c", "namespace": "t4", "value": vi.CLUSTERING},
        {"org": "b", "namespace": "t5", "value": vi.QUEUED},
    ]
    read: list[tuple[Any, list[str]]] = []

    async def read_slots(spec: Any, slots: Sequence[str], **_: Any) -> list[dict[str, Any]]:
        read.append((spec, list(slots)))
        return rows

    monkeypatch.setattr(build.index_state, "read_slots", read_slots)

    found = await build.pass_flights(vector_index_build.DOCUMENTS, [], {}, ["c"], [])

    assert DOCUMENT_INDEX.side_builds == (methods.SHADOW_BUILD_SLOT,)
    assert read == [(DOCUMENT_INDEX, [methods.SHADOW_BUILD_SLOT])]
    assert (found.total, dict(found.by_org)) == (2, {"a": 1, "b": 1})


def test_the_shadows_turns_take_builds_under_way_first_and_the_queued_oldest_first() -> None:
    """The queued wait their turn by when their wait began: a row written again for a
    changed wait, younger than a row queued after it, keeps its place ahead."""

    def queued(at: datetime, age_ms: int) -> dict[str, Any]:
        return {"value": vi.QUEUED, "detail": {vi.QUEUED_AT: vi.stamp_text(at)}, "age_ms": age_ms}

    began = datetime(2030, 1, 1, tzinfo=UTC)
    rows = {
        "queued_new": queued(began + timedelta(minutes=5), age_ms=500),
        "unbegun": {},
        "ready": {"value": vi.READY},
        "queued_old_rewritten": queued(began, age_ms=10),
        "verifying": {"value": vi.VERIFYING},
    }
    assert sorted(rows, key=lambda name: app._turn_order(rows[name])) == [
        "verifying",
        "ready",
        "queued_old_rewritten",
        "queued_new",
        "unbegun",
    ]


async def test_the_rewrite_reads_each_clustered_set_alone_and_moves_its_rows_in_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Set 0 and a set read whole are never read; each clustered set's rows go to its
    own run's clusters; then the centroids move to their rows' means and the check
    waits on the deletes."""
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(
                vi.CLUSTERING, phase=vi.PHASE_REWRITE, generation=5, numbered=5, sets=SETS
            ),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    world.generations = {5: _generation(10, 11, 12, 13)}

    world.copy = [
        _row(0, "a", [1.0, 0.0]),
        _row(1, "b", [1.0, 0.1]),
        _row(1, "c", [0.1, 1.0]),
        _row(2, "d", [1.0, 0.0]),
        _row(3, "e", [0.2, 1.0]),
    ]
    world.unapplied = 0

    async def unapplied(org: str, namespace: str) -> int:
        # Every batch's deletes are applied; once the rewrite is done, one is not.
        return 1 if world.rows[methods.SHADOW_BUILD_SLOT]["value"] == vi.VERIFYING else 0

    monkeypatch.setattr(copy_repo, "rewrites_unapplied", unapplied)

    assert await world.turn() == vi.VERIFYING

    assert {s for s, _ids, _within in world.reads} == {1, 3}
    assert all(within for _s, _ids, within in world.reads)
    assert {(s, ids) for s, ids, _w in world.reads} == {(1, (10, 11)), (3, (12, 13))}
    assert world.moved == [
        ((10, 11), [(1, 0, "b", 0, 1), (1, 0, "c", 0, 1)]),
        ((12, 13), [(3, 0, "e", 0, 1)]),
    ]
    assert {r["source_uri"]: r["cid"] for r in world.copy if r["set_id"] in (0, 2)} == {
        "a": 0,
        "d": 0,
    }
    assert all(10 <= r["cid"] <= 11 for r in world.copy if r["set_id"] == 1)
    value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert value == vi.VERIFYING and detail["phase"] == vi.PHASE_VERIFY
    assert detail["generation"] == 6 and list(world.generations[6].ids) == [10, 11, 12, 13]
    assert detail[vector_ivf_build.WAITING] == 1 and "cursor" not in detail
    # Each batch, the read that finds none left and the write of the members' centroids
    # stamp their start on the build row first, and every later write keeps the last.
    assert world.events == ["stamp", "batch", "stamp", "batch", "stamp", "stamp", "centroids"]
    last = max(i for i, (*_w, stamp) in enumerate(world.writes, 1) if vi.FILL_STARTED_AT in stamp)
    assert last < len(world.writes)
    assert world.rows[methods.SHADOW_BUILD_SLOT]["detail"][vi.FILL_STARTED_AT] == vi.stamp_text(
        CLOCK + timedelta(seconds=last)
    )


async def test_a_build_that_waits_on_its_deletes_fails_once_it_waited_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit_ms = vector_ivf_build.DELETES_WAIT_SECONDS * 1000
    verifying: dict[str, Any] = {"phase": vi.PHASE_VERIFY, "generation": 6, "sets": SETS}
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.VERIFYING, **verifying),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    world.unapplied = 3

    assert await world.turn() == vi.VERIFYING
    assert world.written(methods.SHADOW_BUILD_SLOT)[-1][1][vector_ivf_build.WAITING] == 3
    written = len(world.writes)
    world.rows[methods.SHADOW_BUILD_SLOT]["age_ms"] = limit_ms - 1
    assert await world.turn() == vi.VERIFYING and len(world.writes) == written

    world.rows[methods.SHADOW_BUILD_SLOT]["age_ms"] = limit_ms
    assert await world.turn() == vi.FAILED
    _value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert detail["reason"] == vi.DELETES_UNAPPLIED and detail["prune"] == 7
    assert world.failed == [(vector_ivf_build.COPY_TABLE_NAME, vi.DELETES_UNAPPLIED)]


@pytest.mark.parametrize(
    ("verdict", "value"), [(vector_ivf_build.PASSED, vi.READY), (vi.FAILED, vi.FAILED)]
)
async def test_a_served_or_failed_check_drops_its_kept_reference(
    monkeypatch: pytest.MonkeyPatch, verdict: str, value: str
) -> None:
    """The sample and exact scans a cut check kept serve that check alone: the build row
    a serve or a failure writes holds none of them."""
    kept = vector_ivf_build.reference_detail([("u1", 0, 1)], [{("n0", 0, 1): 0.1}])
    verifying: dict[str, Any] = {
        "phase": vi.PHASE_VERIFY,
        "generation": 6,
        "sets": SETS,
        vector_ivf_build.RECALL_REFERENCE: {**kept, "sets": [1]},
    }
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.VERIFYING, **verifying),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )
    world.generations = {6: _generation(10, 11, 12, 13)}

    async def check_recall(*_: Any, **__: Any) -> domain.Recall:
        return domain.Recall(2, 0.97 if verdict == vector_ivf_build.PASSED else 0.5, verdict)

    monkeypatch.setattr(app, "check_recall", check_recall)

    assert await world.turn() == value
    _value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert vector_ivf_build.RECALL_REFERENCE not in detail
    assert bool(world.written(methods.SHADOW_GENERATION_SLOT)) == (value == vi.READY)
    if value == vi.READY:
        # The serve's count of each set's fresh tier goes on the build row as well.
        named = world.written(methods.SHADOW_GENERATION_SLOT)[-1][1]
        assert detail[domain.FRESH] == named[domain.FRESH] == [[1, 0], [3, 0]]


async def test_a_failed_build_begins_again_a_day_after_its_last_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retry_ms = vector_ivf_build.FAILED_RETRY_SECONDS * 1000
    failed = {"reason": vi.RECALL_CHECK_FAILED, "generation": 6, "numbered": 6}
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(vi.FAILED, age_ms=retry_ms - 1, **failed),
            methods.SHADOW_GENERATION_SLOT: _named(0, age_ms=UNREAD_MS),
        },
    )

    assert await world.turn() == vi.FAILED and not world.writes

    world.rows[methods.SHADOW_BUILD_SLOT]["age_ms"] = retry_ms
    assert await world.turn(budget_left=1.0) == vi.CLUSTERING
    value, detail = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert value == vi.CLUSTERING
    assert detail == {"method": vi.IVF, "model": MODEL, "phase": vi.PHASE_TRAIN, "numbered": 6}


async def test_a_settled_build_prunes_only_once_no_read_routes_by_what_it_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(
                vi.READY, age_ms=UNREAD_MS - 1, generation=7, prune=7, sets=SETS
            ),
            methods.SHADOW_GENERATION_SLOT: _named(7, sets=SETS),
        },
    )
    world.generations = {5: _generation(10), 6: _generation(10), 7: _generation(10, 11)}

    assert await world.turn() == vi.READY and not world.deleted

    world.rows[methods.SHADOW_BUILD_SLOT]["age_ms"] = UNREAD_MS
    assert await world.turn() == vi.READY
    assert world.deleted == [("below", 7, 7)] and set(world.generations) == {7}
    assert "prune" not in world.written(methods.SHADOW_BUILD_SLOT)[-1][1]


async def test_a_recorded_delete_recentres_the_serving_clusters_under_the_same_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new generation with the same ids, each centroid the mean of its rows left; the
    `generation` row names it with the detail it had, and the recorded clusters settle."""
    named: dict[str, Any] = {"sets": [[1, 10, 11]], "probes": 2}
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(
                vi.READY, generation=7, numbered=7, sets=[[1, 10, 11]]
            ),
            methods.SHADOW_GENERATION_SLOT: _named(7, **named),
            methods.SHADOW_RECENTRE_SLOT: {
                "value": "1",
                "detail": {"clusters": [[10, 1]]},
                "age_ms": 0,
            },
        },
    )
    world.generations = {7: _generation(10, 11)}
    world.due = vector_recentre.Due(2, {10: 1})
    world.copy = [
        {"set_id": 1, "cid": 10, "embedding": [1.0, 0.0]},
        {"set_id": 1, "cid": 11, "embedding": [0.0, 1.0]},
    ]

    assert await world.turn() == vi.READY

    assert list(world.generations[8].ids) == [10, 11]
    np.testing.assert_allclose(world.generations[8].matrix, [[1.0, 0.0], [0.0, 1.0]], atol=1e-6)
    value, detail = world.written(methods.SHADOW_GENERATION_SLOT)[-1]
    assert methods.generation_of(value) == 8 and detail == named
    assert world.settled == [world.due]
    _value, built = world.written(methods.SHADOW_BUILD_SLOT)[-1]
    assert (built["generation"], built["prune"]) == (8, 8)


@pytest.mark.parametrize(
    ("sizes", "checked", "begins"),
    [
        ({1: {10: 60, 11: 60, 0: 10}, 2: {0: 40}}, 0, False),
        ({1: {10: 60, 11: 60, 0: 10}, 2: {0: 150}}, 0, True),
        ({1: {10: 60, 11: 60, 0: 200}}, 0, True),
        ({1: {10: 40, 11: 40, 0: 20}}, 0, False),
        ({1: {10: 40, 11: 40, 0: 30}}, 0, True),
        ({1: {10: 40, 11: 40, 0: 30}}, 30, False),
        ({1: {10: 40, 11: 40, 0: 30}}, 10, True),
    ],
)
async def test_the_hourly_look_begins_again_once_a_set_grows_into_clusters(
    monkeypatch: pytest.MonkeyPatch,
    sizes: dict[int, dict[int, int]],
    checked: int,
    begins: bool,
) -> None:
    """A set not clustered that reaches the threshold, or a clustered set whose fresh
    tier holds more rows than its clusters, begins the build again; so does one whose
    fresh tier, short of that, leaves the clamp fewer probes than it left the recall
    check's read beside the fresh tier the serve recorded (`checked`): 30 fresh rows
    beside two clusters of 40 pass the threshold of 100 where the check read none or 10,
    and 20 do not; a check that read the 30 rows passed with the one probe they leave.
    Two clusters of 60 take one probe whatever the fresh tier. Else the row is written
    again, so the next look is an hour on."""
    monkeypatch.setattr(thresholds, "scan_rows", lambda cls: 100)
    monkeypatch.setattr(settings, "vector_ivf_target_cluster_rows", 50)
    world = _World(
        monkeypatch,
        **{
            methods.SHADOW_BUILD_SLOT: _build(
                vi.READY, age_ms=vi.AUDIT_SECONDS * 1000, generation=7, sets=[[1, 10, 11]]
            ),
            methods.SHADOW_GENERATION_SLOT: _named(
                7, sets=[[1, 10, 11]], **{domain.FRESH: [[1, checked]]}
            ),
        },
    )
    world.generations = {7: _generation(10, 11)}
    world.sizes = sizes

    outcome = await world.turn()

    if begins:
        assert world.written(methods.SHADOW_GENERATION_SLOT) == [("", {})]
        assert world.written(methods.SHADOW_BUILD_SLOT)[0][1]["phase"] == vi.PHASE_TRAIN
        assert outcome == vi.CLUSTERING
    else:
        # Written again with each clustered set's fresh tier counted now.
        assert outcome == vi.READY
        assert world.written(methods.SHADOW_BUILD_SLOT) == [
            (
                vi.READY,
                {
                    "method": vi.IVF,
                    "model": MODEL,
                    "generation": 7,
                    "sets": [[1, 10, 11]],
                    domain.FRESH: [[1, sizes[1][0]]],
                },
            )
        ]

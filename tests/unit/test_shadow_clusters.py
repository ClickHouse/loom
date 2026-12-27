"""A derived shadow's clusters, trained within its label sets
(`server/knowledge/domain/shadow_clusters.py`, `server/knowledge/app/shadow_clusters.py`).

A defect these fail on: a cluster that takes rows of two label sets, or a set 0 or a set
below the scan threshold that takes clusters; a row assigned to another set's cluster;
a read that routes a set the reader does not hold, reads a clustered set whole or skips
its fresh tier, or routes set 0; a recall check whose exact side is not the rows the
label predicate gives a reader of the set, that counts the sampled row as its own
neighbour, or that serves below the floor; an erasure that deletes a shadow's rows and
leaves its centroids; a delete outside the lease that records a shadow's clusters under
the shadow's own name, where no state row may be written.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pytest

from server.core import naming
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods
from server.erasure.app import saga_steps
from server.knowledge.app import shadow_clusters as app
from server.knowledge.app import vector_ivf_maintenance
from server.knowledge.domain import shadow_clusters as domain
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_recentre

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


def test_the_ranges_term_reads_a_set_s_clusters_beside_the_whole_pairs() -> None:
    params: dict[str, Any] = {}
    term = copy_repo.shadow_ranges_sql(
        [(SHADOW, 0)], [], params, clusters=[(SHADOW, 1, 0), (SHADOW, 1, 10)]
    )
    assert "(namespace, set_id, cid) IN" in term
    assert " OR " in term
    assert [(SHADOW, 1, 0), (SHADOW, 1, 10)] in params.values()
    assert copy_repo.shadow_ranges_sql([], [], {}) == ""


def test_a_rewrite_batch_moves_only_the_rows_of_clustered_sets() -> None:
    runs = {1: domain.SetRun(1, 10, 11), 3: domain.SetRun(3, 12, 14)}
    rows = [{"set_id": s, "k": i} for i, s in enumerate([0, 1, 1, 2, 3])]
    grouped = domain.by_run(rows, runs)
    assert [(run.set_id, [r["k"] for r in held]) for run, held in grouped] == [
        (1, [1, 2]),
        (3, [4]),
    ]


def test_every_clustered_set_is_sampled_for_the_recall_check() -> None:
    runs = [domain.SetRun(1, 1, 4), domain.SetRun(2, 5, 6), domain.SetRun(3, 7, 8)]
    shares = domain.sample_shares(runs, {1: 98_000, 2: 1_000, 3: 1_000}, 30)
    assert set(shares) == {1, 2, 3}
    assert min(shares.values()) >= 1 and sum(shares.values()) <= 30
    assert shares[1] > shares[2]
    assert domain.sample_shares(runs, {}, 30) == {}


class _Copy:
    """The shadow's copy a recall check reads: each set's sampled rows, an exact answer
    per vector, and a clustered answer that holds the exact one only once enough
    clusters are probed."""

    def __init__(self, needs: int) -> None:
        self.needs = needs
        self.exact_reads: list[tuple[list[tuple[str, int]], bool]] = []
        self.routed: list[tuple[list[tuple[str, int]], list[tuple[str, int, int]]]] = []

    async def sample(self, org: str, shadow: str, *, set_id: int, **_: Any) -> list[Any]:
        return [((f"u{set_id}", 0, 1), [1.0, 0.0])]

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


@pytest.mark.parametrize(("needs", "verdict", "probes"), [(1, "passed", 1), (4, "passed", 4)])
async def test_the_recall_check_widens_its_probes_until_the_floor(
    monkeypatch: pytest.MonkeyPatch, needs: int, verdict: str, probes: int
) -> None:
    """The exact side reads the rows the label predicate gives a reader of the set (set
    0 and the set) at full precision; the clustered side reads set 0 whole and the set
    within its probed clusters; the sampled row is no neighbour of its own."""
    copy = _Copy(needs)
    monkeypatch.setattr(copy_repo, "set_recall_sample", copy.sample)
    monkeypatch.setattr(copy_repo, "shadow_nearest", copy.nearest)
    clusters, runs = _clusters()

    checked = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", probes=1, spent=lambda: False
    )

    assert (checked.verdict, checked.probes, checked.recall) == (verdict, probes, 1.0)
    assert copy.exact_reads == [([(SHADOW, 0), (SHADOW, 1)], True)]
    for pairs, probed in copy.routed:
        assert pairs == [(SHADOW, 0)]
        assert {(ns, s) for ns, s, _c in probed} == {(SHADOW, 1)}
        assert (SHADOW, 1, 0) in probed


async def test_the_recall_check_fails_once_every_cluster_of_the_widest_set_is_probed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    copy = _Copy(needs=99)
    monkeypatch.setattr(copy_repo, "set_recall_sample", copy.sample)
    monkeypatch.setattr(copy_repo, "shadow_nearest", copy.nearest)
    clusters, runs = _clusters()

    checked = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", probes=1, spent=lambda: False
    )

    assert (checked.verdict, checked.probes, checked.recall) == (vi.FAILED, 4, 0.0)
    spent = await app.check_recall(
        "acme", SHADOW, clusters, runs, {1: 40}, model="m", probes=1, spent=lambda: True
    )
    assert spent.verdict == app.SPENT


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


async def test_an_erasure_drops_a_shadows_clusters_under_its_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target's `generation/documents/derived` row names none and every centroid of
    the scope goes, of any generation; nothing is written under the shadow's name."""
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

    async def span(org: str, namespace: str, cls: str, scope: str) -> tuple[int, int]:
        return (3, 4)

    async def delete_other(
        org: str, namespace: str, cls: str, scope: str, *, generation: int
    ) -> None:
        deleted.append((namespace, cls, scope, generation))

    monkeypatch.setattr(vector_ivf_maintenance.index_state, "read_slots", state.read_slots)
    monkeypatch.setattr(vector_ivf_maintenance.index_state, "write_slot", state.write_slot)
    monkeypatch.setattr(vector_ivf_maintenance.vector_centroids, "generation_span", span)
    monkeypatch.setattr(
        vector_ivf_maintenance.vector_centroids, "delete_other_generations", delete_other
    )

    await vector_ivf_maintenance.drop_shadow_clusters("acme", SHADOW)

    assert state.written == [(TARGET, methods.SHADOW_GENERATION_SLOT, "", "{}")]
    assert deleted == [(TARGET, "documents", methods.DERIVED_SCOPE, 0)]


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

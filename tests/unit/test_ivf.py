"""The `ivf` method's pure parts (`server/core/vectors/index/ivf.py`): training,
assignment, routing, the probe clamp, the cluster count and the retrain's means; and the
band allocation over a fake `system.parts` (`budget.allocate_band`).

A defect these fail on: a training that differs between runs of one seed, ignores its
deadline, runs its exact step past it, lets its seeds take the time of its steps, gives
no centroids at all or goes on once its stop raises, a centroid that is not unit length,
a row assigned to another blob's cluster, a route that is not nearest first, a clamp
that drops the nearest probe or keeps one past the threshold, a read that leaves out the
fresh tier or an emptied cluster or spends a probe on one, a cluster count past either
cap, a retrain that moves a cluster's id or keeps a centroid of a cluster no row is left
in, and a band taken from a partition that still holds parts or past the part budget.
"""

from __future__ import annotations

import time
from typing import Any

import numpy as np
import pytest

from server.core.vectors.index import budget, ivf
from server.settings import settings
from tests.unit.clock_fake import ManualClock


def _blobs(
    count: int = 20, per: int = 60, dim: int = 32, seed: int = 3
) -> tuple[np.ndarray, np.ndarray]:
    """`count` well-separated Gaussian blobs on the unit sphere: rows, and each row's blob."""
    rng = np.random.default_rng(seed)
    centres = ivf.unit_rows(rng.normal(size=(count, dim)))
    rows = np.repeat(centres, per, axis=0) + rng.normal(scale=0.02, size=(count * per, dim))
    return ivf.unit_rows(rows), np.repeat(np.arange(count), per)


def test_training_is_deterministic_for_a_seed_and_returns_unit_rows() -> None:
    rows, _ = _blobs()
    far = time.monotonic() + 60
    first = ivf.train(rows.astype(np.float16), 20, seed=7, deadline=far, iters=10)
    again = ivf.train(rows.astype(np.float16), 20, seed=7, deadline=far, iters=10)
    assert first.steps == 10 and first.centroids.dtype == np.float32
    assert first.centroids.shape == (20, 32)
    assert np.array_equal(first.centroids, again.centroids)
    assert np.allclose(np.linalg.norm(first.centroids, axis=1), 1.0, atol=1e-5)
    # the exact step counted each sample row once
    assert int(first.counts.sum()) == len(rows)


def test_a_training_past_its_deadline_still_takes_one_step() -> None:
    rows, _ = _blobs()
    trained = ivf.train(rows, 20, seed=1, deadline=time.monotonic() - 1)
    assert trained.steps == 1 and trained.centroids.shape == (20, 32)
    assert np.allclose(np.linalg.norm(trained.centroids, axis=1), 1.0, atol=1e-5)


def test_the_seeds_take_half_the_time_left_and_a_step_follows_however_long_they_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seeds are given half of the ten seconds left; here they take the whole budget
    and more, and the training still steps once."""
    rows, _ = _blobs()
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(ivf.time, "monotonic", clock.monotonic)
    real = ivf._seed
    given: list[float] = []

    def seed(sample: np.ndarray, clusters: int, rng: Any, deadline: float, stop: Any) -> np.ndarray:
        given.append(deadline)
        clock.t = deadline + 60.0
        return real(sample, clusters, rng, deadline, stop)

    monkeypatch.setattr(ivf, "_seed", seed)
    trained = ivf.train(rows, 20, seed=1, deadline=110.0)
    assert given == [105.0]
    assert trained.steps == 1 and trained.centroids.shape == (20, 32)
    # a deadline already passed gives the seeds no time
    assert ivf.train(rows, 20, seed=1, deadline=50.0).steps == 1
    assert given[-1] == clock.t - 60.0


class _Stopped(Exception):
    pass


@pytest.mark.parametrize("calls", [1, 19, 20, 29, 30, None])
def test_a_training_ends_when_its_stop_raises(calls: int | None) -> None:
    """The stop is asked before each seed but the first, each step and each batch of
    the exact step: 19, 10 and 1 here. Raising on its `calls`th ask ends the training
    there; a stop that never raises is asked 30 times."""
    rows, _ = _blobs()
    asked = 0

    def stop() -> None:
        nonlocal asked
        asked += 1
        if asked == calls:
            raise _Stopped

    def train() -> ivf.Trained:
        return ivf.train(rows, 20, seed=7, deadline=time.monotonic() + 60, iters=10, stop=stop)

    if calls is None:
        assert train().steps == 10 and asked == 30
        return
    with pytest.raises(_Stopped):
        train()
    assert asked == calls


def test_the_exact_step_runs_only_when_it_ends_before_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each step takes a second on a clock the test moves: a sample of four steps' rows
    leaves the exact step out when the deadline is less than four seconds on."""
    rows, _ = _blobs(per=40)  # 800 rows, 4 steps of 200
    clock = ManualClock()
    real = ivf._nearest

    def nearest(batch: np.ndarray, centroids: np.ndarray) -> Any:
        clock.advance(1.0)
        return real(batch, centroids)

    monkeypatch.setattr(ivf, "_nearest", nearest)
    monkeypatch.setattr(ivf.time, "monotonic", clock.monotonic)
    cut = ivf.train(rows, 20, seed=3, deadline=5.0, batch=200, iters=3)
    assert cut.steps == 3 and clock.t == 3.0  # no exact step: 4 more seconds pass 5
    # the counts are the rows each centroid took over the steps
    assert int(cut.counts.sum()) == 3 * 200
    clock.t = 0.0
    whole = ivf.train(rows, 20, seed=3, deadline=7.5, batch=200, iters=3)
    assert whole.steps == 3 and clock.t == 4.0  # the exact step read the sample at once
    assert int(whole.counts.sum()) == len(rows)


def test_every_row_of_a_blob_is_assigned_its_blobs_cluster() -> None:
    rows, blob = _blobs()
    centroids = ivf.train(rows, 20, seed=11, deadline=time.monotonic() + 60).centroids
    cids = ivf.assign(rows, centroids)
    assert cids.dtype == np.uint32 and cids.min() >= 1  # 0 is the fresh tier
    for b in range(20):
        assert len(set(cids[blob == b].tolist())) == 1
    assert len(set(cids.tolist())) == 20
    # with the generation's ids, each row takes the id of its centroid's row
    ids = np.arange(101, 121, dtype=np.uint32)
    assert np.array_equal(ivf.assign(rows, centroids, ids), ids[cids - 1])
    # a float16 sample is assigned as its float32 rows are, a chunk at a time
    assert np.array_equal(ivf.assign(rows.astype(np.float16), centroids), cids)


def test_a_route_is_nearest_first() -> None:
    centroids = ivf.unit_rows(np.array([[1, 0], [0, 1], [-1, 0], [1, 1]], dtype=np.float32))
    query = np.array([1.0, 0.1], dtype=np.float32)
    assert ivf.route(query, centroids, 3) == [1, 4, 2]
    assert ivf.route(query, centroids, 9, np.array([7, 8, 9, 10])) == [7, 10, 8, 9]
    assert ivf.route(query, centroids, 0) == []
    # an id left out takes no probe: the next nearest takes its place
    assert ivf.route(query, centroids, 3, np.array([7, 8, 9, 10]), skip=(10,)) == [7, 8, 9]


def test_the_clamp_keeps_the_nearest_counts_the_fresh_tier_and_cuts_the_tail() -> None:
    sizes = {0: 100, 1: 500, 2: 300, 3: 400}
    assert ivf.clamp([1, 2, 3], sizes, 10_000) == ([1, 2, 3], False)
    assert ivf.clamp([1, 2, 3], sizes, 900) == ([1, 2], True)
    # the fresh tier alone past the threshold: the nearest is still read
    assert ivf.clamp([3, 1], {0: 5_000, 1: 10, 3: 10}, 1_000) == ([3], True)


def _four_clusters(*, fresh: int = 0, empty: tuple[int, ...] = ()) -> ivf.Centroids:
    """Four clusters of ten rows each, a unit row apiece, beside `fresh` rows."""
    return ivf.Centroids(
        generation=1,
        matrix=np.eye(4, 8, dtype=np.float32),
        ids=np.arange(1, 5, dtype=np.uint32),
        sizes={0: fresh, **dict.fromkeys(range(1, 5), 10)},
        band=0,
        empty=empty,
    )


def test_probes_that_cover_every_cluster_widen_nothing() -> None:
    cents = _four_clusters()
    assert ivf.widens(cents, 1, 40) and ivf.widens(cents, 3, 40)
    assert not ivf.widens(cents, 4, 40) and not ivf.widens(cents, 8, 40)
    # twice the probes past the threshold: the clamp would cut them
    assert not ivf.widens(cents, 1, 19)
    assert not ivf.widens(_four_clusters(fresh=30), 1, 40)


def test_probes_that_cover_every_routed_cluster_widen_nothing() -> None:
    """Fails when an emptied cluster, which every read probes and no route takes, counts
    as one more that doubled probes would reach: a check whose probes cover every other
    cluster would run another recall round that reads nothing new."""
    cents = _four_clusters(empty=(4,))
    assert ivf.widens(cents, 1, 40)
    assert not ivf.widens(cents, 3, 40)


def test_a_read_probes_the_fresh_tier_the_emptied_ids_and_its_kept_probes() -> None:
    matrix = ivf.unit_rows(np.array([[1, 0], [0, 1], [-1, 0], [0, 0]], dtype=np.float32))
    ids = np.array([5, 6, 7, 8], dtype=np.uint32)
    cents = ivf.Centroids(
        generation=2,
        matrix=matrix,
        ids=ids,
        sizes={0: 10, 5: 100, 6: 100, 7: 100},
        band=0,
        empty=ivf.empty_ids(ids, matrix),
    )
    query = [1.0, 0.2]
    assert ivf.probe_ids(query, cents, 2, 1_000) == ([0, 8, 5, 6], None)
    # the emptied id, read anyway, takes no probe from a cluster that holds rows
    assert ivf.probe_ids(query, cents, 3, 1_000) == ([0, 8, 5, 6, 7], None)
    # past the threshold the tail is cut, and the probes routed and kept are named
    assert ivf.probe_ids(query, cents, 3, 150) == ([0, 8, 5], (3, 1))


def test_the_cluster_count_hits_both_caps() -> None:
    assert ivf.clusters_for(2_200_000, 10_000, 3072) == (220, None)
    assert ivf.clusters_for(10, 10_000, 3072) == (1, None)
    k, capped = ivf.clusters_for(10**9, 1_000, 8)
    assert (k, capped) == (ivf.MAX_CLUSTERS, ivf.CAPPED_ROUTER)
    k, capped = ivf.clusters_for(10**9, 1_000, 3072)
    assert capped == ivf.CAPPED_SAMPLE and k < ivf.MAX_CLUSTERS
    assert ivf.sample_rows_for(k) * 3072 * 2 <= ivf.TRAIN_SAMPLE_BYTES


def test_the_sample_takes_76_rows_a_cluster() -> None:
    assert ivf.sample_rows_for(220) == 220 * 76


def test_a_new_generation_numbers_above_every_present_id() -> None:
    assert ivf.next_cid([]) == 1
    assert ivf.next_cid({0: 5}) == 1
    assert ivf.next_cid([0, 4, 9]) == 10


def test_a_retrain_keeps_each_id_and_zeroes_a_cluster_with_no_row_left() -> None:
    rows, blob = _blobs(count=3, per=10, dim=8)
    ids = np.array([5, 6, 7], dtype=np.uint32)
    cids = ids[blob]
    keep = blob != 1  # every row of the second cluster was erased
    centroids = ivf.recentre(rows[keep].astype(np.float16), cids[keep], ids)
    assert centroids.shape == (3, 8)
    assert not centroids[1].any()
    assert ivf.empty_ids(ids, centroids) == (6,)
    for at in (0, 2):
        assert np.isclose(np.linalg.norm(centroids[at]), 1.0, atol=1e-3)
        assert float(centroids[at] @ rows[blob == at].mean(axis=0)) > 0.99
    # a row of an id outside the generation counts for none
    stray = ivf.recentre(rows[:1], np.array([99], dtype=np.uint32), ids)
    assert not stray.any()
    # no row at all leaves every centroid a zero row
    none = ivf.recentre(np.empty((0, 8), np.float16), np.empty(0, np.uint32), ids)
    assert none.shape == (3, 8) and not none.any()


def test_a_retrain_sums_its_sample_a_chunk_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    rows, blob = _blobs(count=3, per=10, dim=8)
    ids = np.array([5, 6, 7], dtype=np.uint32)
    whole = ivf.recentre(rows, ids[blob], ids)
    monkeypatch.setattr(ivf, "BATCH", 4)
    assert np.allclose(ivf.recentre(rows, ids[blob], ids), whole, atol=1e-6)


class _Parts:
    """`system.parts` of the copy table, the partitions that hold an active part, and the
    table's max_parts_in_total (`limit`, the server's 100,000 when '')."""

    def __init__(self, parts: dict[int, int], *, fail: bool = False, limit: str = "") -> None:
        self.parts, self.fail, self.limit = parts, fail, limit

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("system.parts unread")
        if sql == budget.MAX_PARTS:
            return {"engine": "MergeTree", "own": self.limit, "plain": 100_000}
        return {"parts": sum(self.parts.values())}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("system.parts unread")
        first = int((params or {}).get("first") or 0)
        return [{"partition": p} for p, n in self.parts.items() if n and p >= first]


@pytest.fixture(autouse=True)
def _unread_limits() -> Any:
    budget.reset_levels()
    yield
    budget.reset_levels()


async def test_the_first_band_is_64(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)
    assert await budget.allocate_band("chunk_ivf", held=set(), ch=_Parts({3: 1})) == (64, None)


async def test_an_erased_namespaces_band_is_taken_once_its_parts_are_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)
    # 72 held no slot and no part: it is free again, below 80
    found = await budget.allocate_band("chunk_ivf", held={64}, ch=_Parts({64: 2, 80: 1}))
    assert found == (72, None)
    # a band whose partitions still hold a part is not taken
    found = await budget.allocate_band("chunk_ivf", held={64}, ch=_Parts({64: 2, 75: 1}))
    assert found == (80, None)


async def test_no_band_past_the_part_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    held = {64, 72}
    room = 120
    monkeypatch.setattr(settings, "vector_index_part_budget", room)
    # every held band and the new one keep 8 partitions beside the table's parts
    fits = room - (len(held) + 1) * ivf.BAND_PARTITIONS
    found = await budget.allocate_band("chunk_ivf", held=held, ch=_Parts({0: fits}))
    assert found == (80, None)
    found = await budget.allocate_band("chunk_ivf", held=held, ch=_Parts({0: fits + 1}))
    assert found == (0, "vector_index_part_budget")


async def test_no_band_past_half_the_copy_tables_part_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy table ClickHouse holds to fewer than twice the setting's parts gives bands
    only within half its limit; the parts of other tables never refuse one."""
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)
    fits = 1_000 - ivf.BAND_PARTITIONS
    found = await budget.allocate_band("chunk_ivf", held=set(), ch=_Parts({0: fits}, limit="2000"))
    assert found == (64, None)
    budget.reset_levels()
    full = _Parts({0: fits + 1}, limit="2000")
    assert await budget.allocate_band("chunk_ivf", held=set(), ch=full) == (
        0,
        "vector_index_part_budget",
    )


async def test_an_unread_part_count_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_part_budget", 2_500)
    with pytest.raises(RuntimeError):
        await budget.allocate_band("chunk_ivf", held=set(), ch=_Parts({}, fail=True))

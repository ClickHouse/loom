"""A content slice's IVF lists (server/knowledge/domain/vector_lists.py): list ids carry
their generation, only the newest complete generation is read, each vector joins its nearest
centre's list and never a zero centre's unless every centre is zero, whatever its batch and
at a near tie too, scored a block at a time, a batch codes again exactly the versions it
restores, narrows or widens, and the close of one that did not land codes again those it
moved while they stay live. A training builds the generation after the newest complete one,
never generation 0, once its slice is due; it merges every list below the minimum and puts
about the square root of the lists above them; a recompute sets each list to its rows' unit
mean, an empty one to zero. A search probes fewer lists of each slice as the slices in scope
grow and more as the caller's readable share falls, holds a slice below the table's first
count at that count's probes, probes at most every list for any table the setting takes,
reads every code row of a slice with no complete generation or few rows, keeps at most the
rescoring limit a shard, and stops rescoring once the best unrescored candidate's estimate
is below the 10th rescored score; a codes partition merges once its rows outside its largest
part pass their share."""

from __future__ import annotations

import dataclasses
import json
import math
import tracemalloc
from datetime import datetime
from fractions import Fraction
from typing import Any

import numpy as np
import pytest

from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import vector_lists as vl
from server.knowledge.domain.content_batch import StoredHead
from server.settings import settings
from server.settings.catalog import KnowledgeSettings, parse_probe_table

AT = datetime(2026, 1, 1)
WIDE, NARROW = b"\x01" * 16, b"\x02" * 16
DOC = b"\x0a" * 16


def test_a_list_id_carries_its_generation_in_its_top_eight_bits() -> None:
    assert vl.list_id(0, 0) == vl.UNTRAINED_LIST == 0
    found = vl.list_id(3, 41)
    assert found == 3 << 24 | 41 and vl.generation_of(found) == 3
    assert vl.generation_of(vl.list_id(255, vl.LISTS_PER_GENERATION - 1)) == 255
    # Two generations' lists never meet.
    assert vl.list_id(1, vl.LISTS_PER_GENERATION - 1) < vl.list_id(2, 0)
    for bad in ((256, 0), (0, vl.LISTS_PER_GENERATION), (-1, 0)):
        with pytest.raises(ValueError):
            vl.list_id(*bad)


def _gen(generation: int, *, complete: bool = True, model: str = "m") -> vl.Generation:
    return vl.Generation(model, generation, complete, AT)


def test_the_newest_complete_generation_is_read_and_an_incomplete_one_never() -> None:
    assert vl.newest_complete([], "m") is None
    # A training's generation before its complete row: the slice still reads the old one.
    training = [_gen(4), _gen(5, complete=False)]
    assert vl.newest_complete(training, "m") == _gen(4)
    assert vl.newest_complete([_gen(4), _gen(5)], "m") == _gen(5)
    assert vl.newest_complete([_gen(5, complete=False)], "m") is None
    # Each model's space has its own.
    assert vl.newest_complete([_gen(4), _gen(9, model="n")], "n") == _gen(9, model="n")
    # Numbers wrap: 0 follows 255.
    assert vl.newest_complete([_gen(255), _gen(0)], "m") == _gen(0)
    assert vl.newer(0, 255) and not vl.newer(255, 0) and not vl.newer(3, 3)
    # A search's plan reads the newest complete generation's lists, from (generation, lists).
    assert vl.newest_lists([]) == 0
    assert vl.newest_lists([(255, 3), (2, 6), (1, 4)]) == 6


def _centres(generation: int, rows: list[tuple[int, list[int], float]]) -> vl.Centres:
    return vl.centres_of(generation, [(vl.list_id(generation, i), v, s) for i, v, s in rows])


def test_each_vector_joins_its_nearest_centres_list_and_never_a_zero_centres() -> None:
    centres = _centres(2, [(0, [100, 0, 0], 0.01), (1, [0, 100, 0], 0.01), (2, [0, 0, 0], 0.0)])
    values = np.array([[90, 10, 0], [5, 120, 0], [-50, -60, 0]], dtype=np.int8)
    # The third vector scores below 0 on both centres, and the zero centre still takes none.
    assert vl.assign(centres, values) == [vl.list_id(2, 0), vl.list_id(2, 1), vl.list_id(2, 0)]
    # A slice with no complete generation has one list.
    assert vl.assign(None, values) == [vl.UNTRAINED_LIST] * 3


def test_a_generation_of_zero_centres_alone_gives_every_vector_its_lowest_list() -> None:
    """Every list emptied by a recompute: the writer and a re-list agree on one list of
    the generation, whatever order its centres were read in."""
    zero = _centres(3, [(4, [0, 0], 0.0), (1, [0, 0], 0.0), (9, [0, 0], 0.0)])
    values = np.array([[5, -5], [-90, 40], [0, 0]], dtype=np.int8)
    assert vl.assign(zero, values) == [vl.list_id(3, 1)] * 3
    # One filled centre takes every vector, as the nearest of one.
    one = _centres(3, [(4, [0, 0], 0.0), (9, [10, 0], 0.01)])
    assert vl.assign(one, values) == [vl.list_id(3, 9)] * 3


def test_a_centres_scale_weighs_its_score() -> None:
    # Equal int8 values, but the second centre's scale makes it the longer vector.
    centres = _centres(1, [(0, [50, 50], 0.01), (1, [50, 40], 0.05)])
    assert vl.assign(centres, np.array([[60, 30]], dtype=np.int8)) == [vl.list_id(1, 1)]


def test_assignment_is_the_nearest_by_dot_product_on_random_vectors() -> None:
    rng = np.random.default_rng(5)
    raw = rng.standard_normal((40, 64)).astype(np.float32)
    rows = [
        (i, list(np.clip(np.rint(c / np.abs(c).max() * 127), -127, 127)), 0.01)
        for i, c in enumerate(raw)
    ]
    centres = _centres(7, rows)
    values = rng.integers(-127, 128, (200, 64)).astype(np.int8)
    expected = [
        int(centres.lists[i]) for i in (values.astype(np.float32) @ centres.vectors.T).argmax(1)
    ]
    assert vl.assign(centres, values) == expected


def test_a_centre_of_another_generations_list_is_refused() -> None:
    with pytest.raises(ValueError, match="another's list"):
        vl.centres_of(1, [(vl.list_id(2, 0), [1, 2], 0.1)])


def test_assignment_never_depends_on_the_batch() -> None:
    # The writer's batch and a training's re-list code one chunk among different rows: the
    # chunk gets one list either way, the exact integer dot products times one scale.
    rng = np.random.default_rng(11)
    centres = vl.centres_of(
        3,
        [
            (vl.list_id(3, i), list(rng.integers(-127, 128, 96)), float(rng.uniform(0.001, 0.01)))
            for i in range(50)
        ],
    )
    values = rng.integers(-127, 128, (300, 96)).astype(np.int8)
    whole = vl.assign(centres, values)
    assert [vl.assign(centres, values[i : i + 1])[0] for i in range(len(values))] == whole
    assert sum((vl.assign(centres, values[i : i + 7]) for i in range(0, 300, 7)), []) == whole
    order = rng.permutation(len(values))
    assert vl.assign(centres, values[order]) == [whole[i] for i in order]
    exact = values.astype(np.int64) @ centres.values.astype(np.int64).T
    best = (exact.astype(np.float64) * centres.scales.astype(np.float64)).argmax(axis=1)
    assert whole == [int(centres.lists[i]) for i in best]


def _near_tie(rng: np.random.Generator) -> tuple[np.ndarray, vl.Centres, int]:
    """A vector x and two centres whose scores for it are equal but for their float32
    scales' rounding: a, and b, which is a with one value moved a unit toward x's, scaled
    by a's scale times (a·x)/(b·x). With the list the exact rational scores rank first."""
    x = rng.integers(-127, 128, 96).astype(np.int8)
    a = rng.integers(-127, 128, 96)
    while int(a @ x.astype(np.int64)) <= 0:
        a = rng.integers(-127, 128, 96)
    j = int(np.flatnonzero((x != 0) & (np.abs(a) < 127))[0])
    b = a.copy()
    b[j] += int(np.sign(x[j]))
    ax, bx = int(a @ x.astype(np.int64)), int(b @ x.astype(np.int64))
    scale_a = np.float32(rng.uniform(0.001, 0.01))
    scale_b = np.float32(scale_a * ax / bx)
    lists = [vl.list_id(1, 0), vl.list_id(1, 1)]
    centres = vl.centres_of(
        1, [(lists[0], list(a), float(scale_a)), (lists[1], list(b), float(scale_b))]
    )
    first = Fraction(bx) * Fraction(float(scale_b)) > Fraction(ax) * Fraction(float(scale_a))
    return x, centres, lists[int(first)]


def test_a_near_tie_takes_the_exact_answer_alone_and_inside_a_batch() -> None:
    # Float32 products of the centres' values and scales rank such a pair by rounding,
    # which differs between one row and a batch of them.
    rng = np.random.default_rng(7)
    for _ in range(200):
        x, centres, exact = _near_tie(rng)
        batch = rng.integers(-127, 128, (64, 96)).astype(np.int8)
        at = int(rng.integers(64))
        batch[at] = x
        assert vl.assign(centres, x[None]) == [exact]
        assert vl.assign(centres, batch)[at] == exact


def test_assignment_holds_a_block_of_scores_whatever_the_lists() -> None:
    # 2,048 rows against 4,096 lists: their whole float64 score matrix would take 64 MiB.
    rng = np.random.default_rng(12)
    centres = vl.centres_of(
        2,
        [(vl.list_id(2, i), list(rng.integers(-127, 128, 8)), 0.01) for i in range(4096)],
    )
    values = rng.integers(-127, 128, (2048, 8)).astype(np.int8)
    tracemalloc.start()
    try:
        vl.assign(centres, values)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3 * vl._BLOCK * vl._BLOCK * 8


def test_a_training_builds_the_newest_incomplete_generation_after_the_newest_complete() -> None:
    assert vl.training([], "m") is None
    assert vl.training([_gen(4)], "m") is None
    assert vl.training([_gen(4), _gen(5, complete=False)], "m") == _gen(5, complete=False)
    # The first training, with no complete generation yet.
    assert vl.training([_gen(1, complete=False)], "m") == _gen(1, complete=False)
    # An incomplete generation older than the complete one is no training's.
    assert vl.training([_gen(3, complete=False), _gen(4)], "m") is None
    # Numbers wrap, and each model's space has its own.
    assert vl.training([_gen(255), _gen(1, complete=False)], "m") == _gen(1, complete=False)
    assert vl.training([_gen(4), _gen(5, complete=False, model="n")], "m") is None


def test_a_training_builds_the_generation_after_the_newest_and_never_generation_zero() -> None:
    assert vl.next_generation(None) == 1
    assert vl.next_generation(_gen(4)) == 5
    # Generation 0 is the untrained slice's one list.
    assert vl.next_generation(_gen(254)) == 255
    assert vl.next_generation(_gen(255)) == 1
    assert vl.newer(vl.next_generation(_gen(255)), 255)


def test_a_slice_trains_past_the_exhaustive_rows_then_at_its_growth() -> None:
    def due(rows: int, done: vl.Generation | None) -> bool:
        return vl.due(rows, done, exhaustive_rows=1000, growth=2.0)

    trained = vl.Generation("m", 1, True, AT, rows=5000, lists=14)
    assert not due(1000, None) and due(1001, None)
    assert not due(9999, trained) and due(10_000, trained)


def test_a_slice_gets_a_list_per_list_rows_within_what_its_sample_can_train() -> None:
    def lists(rows: int, sample_rows: int = 1 << 20) -> int:
        return vl.lists_for(rows, list_rows=355, sample_rows=sample_rows)

    assert lists(0) == lists(354) == 1
    assert lists(10_000) == 28
    assert lists(1_100_000) == 3098
    # The sample holds 76 rows a list.
    assert lists(10**9, sample_rows=7600) == 100


def test_the_coarse_level_holds_about_the_square_root_of_the_lists() -> None:
    assert [vl.coarse_count(n) for n in (1, 2, 3, 100, 355, 3098)] == [1, 1, 2, 10, 19, 56]


def _clustered(rng: np.random.Generator, sizes: list[int], dim: int = 32) -> np.ndarray:
    """Int8 rows around one random direction a cluster, `sizes[i]` rows in cluster `i`."""
    rows = []
    for n in sizes:
        centre = rng.standard_normal(dim)
        rows.append(centre + 0.05 * rng.standard_normal((n, dim)))
    out = np.concatenate(rows)
    return np.clip(np.rint(out / np.abs(out).max(axis=1)[:, None] * 127), -127, 127).astype(np.int8)


def test_training_merges_every_small_list_so_each_centre_averages_the_minimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = np.random.default_rng(3)
    sample = _clustered(rng, [200, 180, 150, 6, 5, 4, 3])
    recentred: list[np.ndarray] = []
    recentre = vl.ivf.recentre

    def spy(rows: np.ndarray, cids: np.ndarray, ids: np.ndarray) -> np.ndarray:
        recentred.append(np.asarray(cids))
        return recentre(rows, cids, ids)

    monkeypatch.setattr(vl.ivf, "recentre", spy)
    trained = vl.train(sample, 7, min_rows=32, seed=9)
    assert 1 < len(trained.fine) <= 7
    assert (trained.rows >= 32).all() and trained.rows.sum() == len(sample)
    # Each fine centre is the unit mean of the sample rows of its list, which `rows` counts.
    [labels] = recentred
    assert np.bincount(labels, minlength=len(trained.fine)).tolist() == trained.rows.tolist()
    for i, centre in enumerate(trained.fine):
        units = sample[labels == i].astype(np.float64)
        mean = (units / np.linalg.norm(units, axis=1)[:, None]).sum(axis=0)
        assert np.allclose(centre, mean / np.linalg.norm(mean), atol=1e-5)
    assert len(trained.coarse) == vl.coarse_count(len(trained.fine))
    assert set(trained.parents.tolist()) <= set(range(len(trained.coarse)))
    # Deterministic for a seed.
    monkeypatch.setattr(vl.ivf, "recentre", recentre)
    again = vl.train(sample, 7, min_rows=32, seed=9)
    assert np.array_equal(again.fine, trained.fine) and np.array_equal(again.rows, trained.rows)


def test_a_sample_too_small_for_the_minimum_trains_one_list() -> None:
    sample = _clustered(np.random.default_rng(4), [10, 9, 8])
    trained = vl.train(sample, 3, min_rows=32, seed=1)
    assert len(trained.fine) == 1 and trained.rows.tolist() == [len(sample)]
    assert trained.parents.tolist() == [0] and len(trained.coarse) == 1


def test_a_training_stopped_raises_out_of_it() -> None:
    sample = _clustered(np.random.default_rng(5), [50, 50])

    def stop() -> None:
        raise RuntimeError("stopped")

    with pytest.raises(RuntimeError, match="stopped"):
        vl.train(sample, 2, min_rows=1, seed=1, stop=stop)


def test_a_coarse_centre_is_its_fine_centres_weighted_by_their_rows() -> None:
    fine = np.array([[1.0, 0.0], [0.0, 1.0], [0.0, -1.0]], dtype=np.float32)
    coarse = vl.coarse_centres(fine, np.array([3, 1, 5]), np.array([0, 0, 2]), 3)
    assert np.allclose(coarse[0], np.array([3.0, 1.0]) / np.sqrt(10.0))
    # A coarse centre with no fine centre under it is zero.
    assert coarse[1].tolist() == [0.0, 0.0]
    assert np.allclose(coarse[2], [0.0, -1.0])


def test_a_recompute_sets_each_list_to_its_rows_unit_mean_and_an_empty_list_to_zero() -> None:
    ids = np.array([vl.list_id(1, i) for i in range(3)], dtype=np.uint32)
    sums = np.zeros((3, 2), dtype=np.float64)
    counts = np.zeros(3, dtype=np.int64)
    # Two pages; a row of a list the generation does not hold counts for none.
    vl.add_rows(
        sums,
        counts,
        ids,
        np.array([ids[0], ids[0], vl.list_id(1, 7)], dtype=np.uint32),
        np.array([[100, 0], [0, 50], [10, 10]], dtype=np.int8),
    )
    vl.add_rows(
        sums, counts, ids, np.array([ids[2]], dtype=np.uint32), np.array([[-3, 4]], dtype=np.int8)
    )
    centres = vl.unit_means(sums)
    assert counts.tolist() == [2, 0, 1]
    assert np.allclose(centres[0], np.array([1.0, 1.0]) / np.sqrt(2.0))
    assert centres[1].tolist() == [0.0, 0.0]
    assert np.allclose(centres[2], [-0.6, 0.8])
    # As stored, the empty list keeps a zero centre, which no vector joins.
    stored = vl.quantized(centres)
    assert stored[1] == ([0, 0], 0.0)
    rows = [(int(ids[i]), values, scale) for i, (values, scale) in enumerate(stored)]
    assigned = vl.assign(vl.centres_of(1, rows), np.array([[0, -100], [1, 0]], dtype=np.int8))
    assert int(ids[1]) not in assigned


def _stored(version: int, at: int, state: str = "live", group: bytes = WIDE) -> StoredHead:
    return cb.stored_head(
        {
            "doc_key": DOC,
            "content_version": version,
            "head_version": at,
            "state": state,
            "revision": 1,
            "content_sha256": "",
            "erased_hashes": [],
            "tags": [],
            "access_group": group,
        }
    )


def _written(version: int, state: str = "live", group: bytes = WIDE) -> dict[str, Any]:
    return {"doc_key": DOC, "content_version": version, "state": state, "access_group": group}


def test_a_batch_codes_again_what_it_restores_narrows_or_widens_and_nothing_else() -> None:
    live = [_stored(10, 1)]
    # A narrowing and a widening: a live head of the same version under another group.
    assert vl.recoded([_written(10, group=NARROW)], live) == {(DOC, 10)}
    assert vl.recoded([_written(10)], [_stored(10, 1, group=NARROW)]) == {(DOC, 10)}
    # A restore: live again after `deleted`.
    assert vl.recoded([_written(10)], [_stored(10, 1, "deleted")]) == {(DOC, 10)}
    # A label, `hidden_visible` or metadata change keeps the state and the group.
    assert vl.recoded([_written(10)], live) == set()
    # A new version has no head before its batch, and its vectors come with it.
    assert vl.recoded([_written(20), _written(10, "superseded")], live) == set()
    # A deletion or a group move of a version that stays deleted codes nothing.
    assert vl.recoded([_written(10, "deleted")], live) == set()
    assert vl.recoded([_written(10, "deleted", NARROW)], [_stored(10, 1, "deleted")]) == set()
    # The newest head decides, and a `withdrawn` one closes a batch that never landed.
    history = [_stored(10, 1, "deleted"), _stored(10, 3), _stored(10, 4, "withdrawn")]
    assert vl.recoded([_written(10)], history) == set()


def test_a_versions_group_is_the_batchs_head_else_its_newest_stored_one() -> None:
    before = [_stored(10, 1), _stored(10, 2, group=NARROW), _stored(11, 1)]
    assert vl.groups_before(before) == {(DOC, 10): NARROW, (DOC, 11): WIDE}
    assert vl.group_of([], before) == vl.groups_before(before)
    assert vl.group_of([_written(11, group=NARROW)], before)[(DOC, 11)] == NARROW
    # A `withdrawn` head names no group.
    assert vl.groups_before([*before, _stored(11, 3, "withdrawn", NARROW)])[(DOC, 11)] == WIDE


def test_a_batch_that_did_not_land_miscoded_the_live_versions_it_moved() -> None:
    """Its heads did not land: what it coded again stays under its head's group only for a
    version whose newest head is live under another group."""
    live = [_stored(10, 1)]
    # A narrowing and a widening of a live version.
    assert vl.miscoded([_written(10, group=NARROW)], live) == {(DOC, 10)}
    assert vl.miscoded([_written(10)], [_stored(10, 1, group=NARROW)]) == {(DOC, 10)}
    # A restore of a version that stays deleted: no head check passes it.
    assert vl.miscoded([_written(10)], [_stored(10, 1, "deleted")]) == set()
    # A head that keeps the group coded nothing, and a new version has no head.
    assert vl.miscoded([_written(10), _written(20)], live) == set()
    # It reads the heads once, so a generator of them answers as a list does.
    assert vl.miscoded([_written(10, group=NARROW)], iter(live)) == {(DOC, 10)}


# -- the vector leg --------------------------------------------------------------------------

TABLE = parse_probe_table(settings.content_probe_table)


def test_a_slice_probes_fewer_lists_as_the_slices_grow_and_more_as_its_share_falls() -> None:
    def probes(lists: int = 1023, slice_count: int = 1, share: float = 1.0) -> int:
        return vl.probes(TABLE, lists=lists, slice_count=slice_count, share=share)

    assert probes() == 123
    by_slices = [probes(slice_count=n) for n in (1, 3, 6, 12, 24)]
    assert by_slices == sorted(by_slices, reverse=True) and by_slices[-1] == by_slices[-2] == 100
    by_share = [probes(share=s) for s in (1.0, 0.3, 0.1, 0.01, 0.001)]
    assert by_share == sorted(by_share) and by_share[-1] == 492
    # Held at the table's smallest share, a share of 0 too.
    assert probes(share=0.0001) == probes(share=0) == 492
    # Between two counts in log space, and grown at the slope past the last.
    assert 31 < probes(lists=181) < 53
    assert probes(lists=4092) == math.ceil(123 * 4**0.75)
    # Never more lists than the slice holds.
    assert probes(lists=2, share=0.001) == 2
    assert vl.probes(TABLE, lists=1, slice_count=1000, share=1.0) == 1


def test_a_slice_below_the_tables_first_count_takes_its_probes_capped_at_every_list() -> None:
    def probes(lists: int, slice_count: int = 1, share: float = 1.0) -> int:
        return vl.probes(TABLE, lists=lists, slice_count=slice_count, share=share)

    # A lone slice read whole: the first count's 21 probes, at most every list.
    assert [probes(n) for n in (5, 19, 21)] == [5, 19, 21]
    assert {probes(n) for n in range(22, 65)} == {21}
    # The factors still apply: 21 x 0.81 at 12 slices and 21 x 1.26 at a tenth, rounded up.
    assert [probes(n, slice_count=12) for n in (5, 18, 19, 64)] == [5, 18, 18, 18]
    assert [probes(n, share=0.1) for n in (20, 30, 64)] == [20, 27, 27]
    # The slope applies past the last count alone, however steep.
    steep = dataclasses.replace(TABLE, slope=1e308)
    assert [vl.probes(steep, lists=n, slice_count=1, share=1.0) for n in (2, 40)] == [2, 21]


def test_a_table_the_setting_takes_never_overflows_the_probes() -> None:
    def plan(table: dict[str, Any], lists: int) -> int:
        taken = KnowledgeSettings(content_probe_table=json.dumps(table)).content_probe_table
        stats = vl.SliceStats(9, "m", lists, 2_000_000, 2_000_000)
        probed = vl.plan(
            stats,
            slice_count=1,
            filter_share=1.0,
            table=parse_probe_table(taken),
            exhaustive_rows=1000,
        )
        return probed.probes

    base = json.loads(settings.content_probe_table)
    # Values whose product passes a float's range, and a slope whose growth does.
    huge = {**base, "lists": [[64, 1e300], [1023, 1e308]], "shares": [[1, 1e300], [0.1, 1e301]]}
    assert plan(huge, 512) == 512
    assert plan({**base, "slope": 2000}, 4096) == 4096
    # Shrunk past a float's range to no probes: one list.
    tiny = {**base, "lists": [[64, 1e-300]], "shares": [[1, 1e-300]], "slices": [[1, 1e-300]]}
    assert plan(tiny, 8) == 1


def _stats(*, lists: int = 1023, rows: int = 2_000_000, raised: int = 0) -> vl.SliceStats:
    return vl.SliceStats(9, "m", lists, rows, rows // 10, raised)


def test_a_slice_with_no_complete_generation_or_few_rows_is_read_whole_else_probed() -> None:
    def plan(stats: vl.SliceStats, **kw: Any) -> vl.Slice:
        return vl.plan(
            stats,
            slice_count=1,
            filter_share=kw.pop("filter_share", 1.0),
            table=TABLE,
            exhaustive_rows=kw.pop("exhaustive_rows", 1_100_000),
        )

    assert plan(_stats(lists=0)) == vl.Slice(9, "m", 0)
    assert plan(_stats(rows=1_100_000)) == vl.Slice(9, "m", 0)
    # The readable share (a tenth here) and the filter's multiply.
    assert plan(_stats()).probes == vl.probes(TABLE, lists=1023, slice_count=1, share=0.1)
    assert plan(_stats(), filter_share=0.1).probes == vl.probes(
        TABLE, lists=1023, slice_count=1, share=0.01
    )
    # The recall check's probes raise it, within the lists the generation holds.
    assert plan(_stats(raised=700)).probes == 700
    assert plan(_stats(lists=300, raised=700)).probes == 300
    assert plan(_stats(raised=3)).probes == vl.probes(TABLE, lists=1023, slice_count=1, share=0.1)
    # A slice the bitmaps count no row of reads as wholly readable.
    assert vl.SliceStats(9, "m", 0, 0, 0).share == 1.0


def test_a_shard_keeps_twice_the_limit_over_the_shards_within_a_round_and_the_limit() -> None:
    def keep(shards: int) -> int:
        return vl.shard_keep(shards, round_=200, limit=2000)

    assert [keep(n) for n in (1, 2, 3, 20, 100)] == [2000, 2000, 1334, 200, 200]


def test_rescoring_stops_once_the_best_unrescored_estimate_is_below_the_tenth_score() -> None:
    codes = [float(c) for c in range(20, 0, -1)]
    scores = [2.0 * c for c in codes]  # 10th best: 22
    assert vl.rescoring_done(codes, scores, None, margin=4.0)
    assert vl.rescoring_done(codes, scores, 10, margin=4.0)
    assert not vl.rescoring_done(codes, scores, 11, margin=4.0)
    # Too few rescored to fit a line: never before the 10th.
    assert not vl.rescoring_done(codes[:9], scores[:9], 0, margin=4.0)
    # A noisy fit lifts the estimate by its residuals' deviation times the margin.
    rng = np.random.default_rng(3)
    noisy = [s + float(e) for s, e in zip(scores, rng.normal(scale=2.0, size=20), strict=True)]
    tenth = sorted(noisy, reverse=True)[9]
    assert vl.rescoring_done(codes, noisy, 0, margin=4.0)
    assert not vl.rescoring_done(codes, noisy, (tenth - 1) / 2, margin=4.0)


def test_a_codes_partition_merges_once_its_rows_outside_its_largest_part_pass_the_share() -> None:
    assert not vl.merge_due(0, 0, share=0.0025)
    assert not vl.merge_due(10_000, 10_000, share=0.0025)
    assert not vl.merge_due(10_000, 9_975, share=0.0025)
    assert vl.merge_due(10_000, 9_974, share=0.0025)

"""The lexical leg's plan from a scope's term statistics
(server/knowledge/domain/content_postings.py, server/knowledge/app/content_bm25.py) and the
refresh that copies content shards' term counts to the cell's rollup
(server/knowledge/app/content_term_stats.py): fake shard and cell clients that answer the
modules' statements from rows, and the shard's page statement on clickhouse-local."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from scripts.codegen import content_schema
from server.core import bm25, ch, content_directory, content_placement, org_registry, ttl_cache
from server.knowledge.app import content_bm25, content_term_stats
from server.knowledge.domain import content_postings as postings
from server.knowledge.domain.content_postings import (
    CORPUS_TERM,
    LEVELS,
    PairRead,
    ScopeStats,
    TermRead,
    TermStats,
)
from server.knowledge.store import content_search as search_store
from server.knowledge.store import content_term_stats as store
from server.knowledge.store import vector_codes
from server.settings import settings
from server.workers import pass_context, supervisor
from server.workers.registry import worker_spec
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock
from tests.unit.schema_ddl import column_names

_KEYS = 1 << 64


def _crossings(levels: Sequence[int]) -> tuple[tuple[int, int, int], ...]:
    """`TermStats.crossings` of postings at `levels`, as `stats_sql` keeps them: each level,
    best first, where the running count reaches a power of two, and the last."""
    held = sorted(Counter(levels).items())
    out: list[tuple[int, int, int]] = []
    running = 0
    for i, (lv, n) in enumerate(held):
        if (running + n).bit_length() > running.bit_length() or i == len(held) - 1:
            out.append((lv, running, n))
        running += n
    return tuple(out)


# -- the plan -----------------------------------------------------------------------------


def _skewed_split(total: int, seed: int) -> tuple[list[TermStats], np.ndarray, np.ndarray]:
    """One term's postings in a namespace over 32 slices of skewed sizes whose chunk lengths
    differ: the largest slices hold the longest chunks, so the lightest postings. Each
    slice's counts, and every posting's term count, chunk length and key."""
    rng = np.random.default_rng(seed)
    weights = 1.2 ** np.arange(32)
    sizes = rng.multinomial(total, weights / weights.sum())
    stats: list[TermStats] = []
    tf: list[np.ndarray] = []
    lengths: list[np.ndarray] = []
    keys: list[np.ndarray] = []
    for i, n in enumerate(sizes):
        if not n:
            continue
        length = np.maximum(5, rng.lognormal(np.log(40 + 12 * (31 - i)), 0.5, n)).astype(int)
        counts = np.minimum(rng.geometric(0.6, n), length)
        levels = [postings.level(int(t), int(dl)) for t, dl in zip(counts, length, strict=True)]
        stats.append(TermStats(int(n), _crossings(levels)))
        tf.append(counts)
        lengths.append(length)
        keys.append(rng.integers(0, _KEYS, n, dtype=np.uint64))
    return stats, np.stack([np.concatenate(tf), np.concatenate(lengths)]), np.concatenate(keys)


def _taken(read: TermRead, levels: np.ndarray, keys: np.ndarray) -> np.ndarray:
    """Which postings every shard's read of `read` takes; a read to a limit takes the best
    in (level, key) order."""
    if read.limit is not None:
        best = np.lexsort((keys, levels))[: read.limit]
        return np.isin(np.arange(len(levels)), best)
    if read.level is None:
        return np.ones(len(levels), dtype=bool)
    at = levels == read.level
    at &= keys < np.uint64(read.key)
    return (levels < read.level) | at


@dataclass(frozen=True)
class _Namespace:
    """A namespace's postings of one term over three slices: each slice's counts, and
    every posting's level, term count, chunk length and key."""

    slices: list[TermStats]
    levels: np.ndarray
    tf: np.ndarray
    lengths: np.ndarray
    keys: np.ndarray

    def merged(self) -> TermStats:
        return postings.merged(self.slices)


def _namespace(n: int, length: float, seed: int) -> _Namespace:
    """`n` postings of a term in chunks of about `length` words, over three slices."""
    rng = np.random.default_rng(seed)
    lengths = np.maximum(5, rng.lognormal(np.log(length), 0.5, n)).astype(int)
    tf = np.minimum(rng.geometric(0.6, n), lengths)
    levels = np.array([postings.level(int(t), int(dl)) for t, dl in zip(tf, lengths, strict=True)])
    keys = rng.integers(0, _KEYS, n, dtype=np.uint64)
    cuts = np.cumsum(rng.multinomial(n, [0.5, 0.3, 0.2]))[:-1]
    parts = np.split(np.arange(n), cuts)
    slices = [TermStats(len(p), _crossings(levels[p].tolist())) for p in parts if len(p)]
    return _Namespace(slices, levels, tf, lengths, keys)


def _scope(namespaces: dict[int, _Namespace], term: int = 7) -> ScopeStats:
    """The statistics of a scope of `namespaces`, each chunk holding the term once."""
    chunks = sum(len(ns.levels) for ns in namespaces.values())
    length = int(sum(ns.lengths.sum() for ns in namespaces.values()))
    held = {ns_id: ns.merged() for ns_id, ns in namespaces.items()}
    return ScopeStats(chunks * 100, length * 100, {term: held}, tuple(sorted(namespaces)), {})


def _plan(scope: ScopeStats, terms: Sequence[int], budget: int, share: float = 1.0) -> Any:
    """The plan for a reader of `share` of every namespace of `scope`."""
    shares = dict.fromkeys(scope.namespaces, share)
    return postings.plan(
        scope, terms, shares, budget=budget, margin=2.0, cap=0.1, widen_below=0.3, widen_max=8.0,
        cut_ranges=64, withholding=(),
    )  # fmt: skip


def _reads(plan: Any) -> dict[int, TermRead]:
    """A one-term plan's read in each namespace."""
    found = {r.ns_id: r for r in plan.reads}
    assert len(found) == len(plan.reads)
    return found


@pytest.mark.parametrize("budget", [64, 1024])
@pytest.mark.parametrize("times", [2.5, 16, 300])
@pytest.mark.parametrize("seed", [1, 2])
def test_merged_crossings_read_about_twice_the_budget_and_every_one_of_the_namespaces_best(
    budget: int, times: float, seed: int
) -> None:
    stats, (tf, lengths), keys = _skewed_split(int(times * budget), seed)
    levels = np.array([postings.level(int(t), int(dl)) for t, dl in zip(tf, lengths, strict=True)])
    merged = postings.merged(stats)
    assert merged.chunks == len(levels)
    read = postings.term_read(3, 7, merged, 2 * budget)
    assert read.level is not None and read.ns_id == 3
    taken = _taken(read, levels, keys)
    assert 1.5 * budget <= taken.sum() <= 2.5 * budget
    # The namespace's best by BM25 at its own average length, which levels only
    # approximate: every one is read.
    avgdl = float(lengths.mean())
    scores = [
        bm25.term(float(t), 1.0, dl=float(dl), avgdl=avgdl)
        for t, dl in zip(tf, lengths, strict=True)
    ]
    best = np.argsort(-np.array(scores), kind="stable")[:budget]
    assert taken[best].all()


@pytest.mark.parametrize("budget", [64, 512])
def test_each_namespace_reads_about_twice_the_budget_at_its_own_boundary(budget: int) -> None:
    # Skewed lengths and weights: chunks of 30 to 900 words, lists of a third of the budget
    # to 300 times it.
    namespaces = {
        1: _namespace(300 * budget, 30, 1),
        2: _namespace(40 * budget, 900, 2),
        3: _namespace(5 * budget, 200, 3),
        4: _namespace(budget // 3, 60, 4),
    }
    scope = _scope(namespaces)
    plan = _plan(scope, [7], budget)
    reads = _reads(plan)
    assert set(reads) == {1, 2, 3, 4} and plan.cut == {1, 2, 3}
    avgdl = scope.length / scope.chunks
    for ns_id, ns in namespaces.items():
        taken = _taken(reads[ns_id], ns.levels, ns.keys)
        if len(ns.levels) > 2 * budget:
            assert 1.5 * budget <= taken.sum() <= 2.5 * budget
        else:
            assert taken.all()
        # The namespace's best by BM25 as the search scores them: every one is read.
        scores = [
            bm25.term(float(t), 1.0, dl=float(dl), avgdl=avgdl)
            for t, dl in zip(ns.tf, ns.lengths, strict=True)
        ]
        best = np.argsort(-np.array(scores), kind="stable")[:budget]
        assert taken[best].all()


def test_a_namespace_whose_weights_run_lower_keeps_its_own_budget() -> None:
    budget = 256
    heavy, light = _namespace(200 * budget, 30, 5), _namespace(4 * budget, 600, 6)
    scope = _scope({1: heavy, 2: light})
    reads = _reads(_plan(scope, [7], budget))
    taken = _taken(reads[2], light.levels, light.keys)
    assert 1.5 * budget <= taken.sum() <= 2.5 * budget
    # One boundary over the whole scope, from the slices' crossings merged together, reads
    # the heavier namespace's postings alone.
    whole = postings.merged([*heavy.slices, *light.slices])
    one = postings.term_read(0, 7, whole, 2 * budget)
    assert not _taken(one, light.levels, light.keys).any()
    assert _taken(one, heavy.levels, heavy.keys).sum() >= 1.5 * budget


def test_a_short_list_is_read_whole_whatever_the_other_namespaces_hold() -> None:
    budget = 1024
    short = _namespace(100, 80, 7)
    alone = _plan(_scope({1: short}), [7], budget)
    assert alone.reads == (TermRead(1, 7),) and alone.cut == frozenset()
    # A long list of the term in another namespace changes neither the short list's read
    # nor what it takes.
    wide = _plan(_scope({1: short, 2: _namespace(100 * budget, 80, 8)}), [7], budget)
    assert _reads(wide)[1] == alone.reads[0] and wide.cut == {2}


@pytest.mark.parametrize("grown", [1, 50 * 2 * 256])
def test_a_short_list_that_grows_before_the_refresh_is_read_whole_then_cut(grown: int) -> None:
    budget = 256
    counted = _namespace(100, 80, 9)
    stale = _reads(_plan(_scope({1: counted}), [7], budget))[1]
    assert stale == TermRead(1, 7)
    # Written since the counts, in chunks long enough that their postings sit past the last
    # counted level: one posting, or fifty times the target. The read takes them all.
    since = _namespace(grown, 4000, 10)
    last = counted.merged().crossings[-1][0]
    assert (since.levels > last).any()
    levels = np.concatenate([counted.levels, since.levels])
    keys = np.concatenate([counted.keys, since.keys])
    assert _taken(stale, levels, keys).all()
    # Once the refresh counts them, a list past the target is cut at its boundary like any
    # long list.
    both = _Namespace(
        [*counted.slices, *since.slices],
        levels,
        np.concatenate([counted.tf, since.tf]),
        np.concatenate([counted.lengths, since.lengths]),
        keys,
    )
    plan = _plan(_scope({1: both}), [7], budget)
    if len(levels) > 2 * budget:
        assert plan.cut == {1}
        assert 1.5 * budget <= _taken(plan.reads[0], levels, keys).sum() <= 2.5 * budget
    else:
        assert plan.reads == (TermRead(1, 7),)


def test_a_term_within_the_target_is_read_whole_and_tau_ends_a_level_or_cuts_its_keys() -> None:
    stats, _, _ = _skewed_split(100, 3)
    assert postings.term_read(2, 7, postings.merged(stats), 100) == TermRead(2, 7)
    # The target ends where τ ends: the whole level, as the levels before the next.
    stats_ = TermStats(3, ((0, 0, 4), (5, 4, 2), (9, 6, 10)))
    ended = postings.term_read(2, 7, stats_, 6)
    assert ended == TermRead(2, 7, 6, 0)
    levels = np.array([0] * 4 + [5] * 2 + [9] * 10)
    keys = np.arange(16, dtype=np.uint64) << np.uint64(59)
    assert _taken(ended, levels, keys).sum() == 6
    # Half of τ's postings: half the keys.
    assert postings.term_read(2, 7, stats_, 5) == TermRead(2, 7, 5, 1 << 63)


def test_the_estimate_is_exact_at_each_kept_level_and_the_dense_curve_is_the_same() -> None:
    rng = np.random.default_rng(5)
    for _ in range(50):
        lv = rng.integers(0, LEVELS, int(rng.integers(1, 5000))).tolist()
        crossings = _crossings(lv)
        counts = np.cumsum(np.bincount(lv, minlength=LEVELS))
        for level, before, n in crossings:
            assert postings.through(crossings, level) == before + n == counts[level]
            assert postings.through(crossings, level - 1) == before
            assert before == (counts[level - 1] if level else 0)
        dense = postings._dense(crossings)
        assert dense == pytest.approx([postings.through(crossings, x) for x in range(LEVELS)])
        # Between two kept levels the counts differ by less than twice, so is the estimate.
        assert (dense <= counts * 2).all() and (dense * 2 >= counts).all()


def test_merging_sums_the_slices_and_keeps_one_slice_as_it_is() -> None:
    one = TermStats(4, ((3, 0, 2), (9, 2, 5)))
    assert postings.merged([one]) == one
    assert postings.merged([]) == TermStats(0, ())
    # A slice whose postings all ended, or whose count is a delta not yet corrected, adds
    # no chunk and no level.
    assert postings.merged([one, TermStats(-2, ())]) == one
    assert postings.merged([TermStats(0, ()), TermStats(-1, ())]) == TermStats(0, ())
    two = postings.merged([one, one])
    assert two.chunks == 8
    assert postings.through(two.crossings, 3) == pytest.approx(4)
    assert postings.through(two.crossings, 9) == pytest.approx(14)
    assert postings.through(two.crossings, LEVELS - 1) == pytest.approx(14)


def test_a_term_above_the_cap_draws_no_candidates_and_still_counts_in_the_idfs() -> None:
    common, rare = postings.term_id("common"), postings.term_id("rare")
    # Common is in 101 of the scope's 1,000 chunks over its two namespaces, rare in 100.
    scope = ScopeStats(
        1000,
        200_000,
        {
            common: {1: TermStats(60, ((0, 0, 30_000),)), 2: TermStats(41, ((0, 0, 20_000),))},
            rare: {1: TermStats(100, ((0, 0, 50_000),))},
        },
        (1, 2),
        {},
    )
    plan = _plan(scope, [common, rare, rare], 100)
    assert [(r.ns_id, r.term) for r in plan.reads] == [(1, rare), (2, rare)]
    assert set(plan.summed.idfs) == {common, rare}
    assert plan.summed.n == 1000 and plan.summed.avgdl == 200.0
    assert plan.summed.idfs[common] == bm25.idf(101, 1000)
    held, unheld = plan.reads
    assert held.level == 0 and held.key == int(200 / 50_000 * _KEYS)
    assert unheld == TermRead(2, rare, limit=200) and plan.cut == {1}


def test_a_term_the_statistics_hold_no_postings_of_reads_its_best_to_the_target_on_each_shard() -> (
    None
):
    held, new, ended = (postings.term_id(w) for w in ("held", "new", "ended"))
    scope = ScopeStats(
        1000,
        200_000,
        {held: {1: TermStats(5, ((0, 0, 5),))}, ended: {2: TermStats(0, ())}},
        (1, 2),
        {},
    )
    plan = _plan(scope, [held, new, ended], 100, share=0.5)
    assert plan.reads == (
        TermRead(1, held),
        TermRead(2, held, limit=200),
        TermRead(1, new, limit=200),
        TermRead(2, new, limit=200),
        TermRead(1, ended, limit=200),
        TermRead(2, ended, limit=200),
    )
    assert plan.cut == frozenset()
    # Not counted yet: the IDF of a term no chunk holds.
    assert plan.summed.idfs[new] == bm25.idf(0, 1000)
    # An empty scope: every term so, at no cap.
    plan = _plan(ScopeStats(0, 0, {}, (3,), {}), [new], 100, share=0.0)
    assert plan.reads == (TermRead(3, new, limit=1600),)


def test_a_narrow_reader_widens_its_read_up_to_the_most() -> None:
    def widen(share: float | None) -> float:
        return postings.widening(share, below=0.3, most=8.0)

    assert [widen(s) for s in (1.0, 0.3, 0.1, 0.0375, 0.03, 0.0, None)] == pytest.approx(
        [1.0, 1.0, 3.0, 8.0, 8.0, 8.0, 8.0]
    )
    t = postings.term_id("alpha")
    scope = ScopeStats(100, 1000, {t: {4: TermStats(5, ((0, 0, 1 << 40),))}}, (4,), {})

    def key(share: float) -> int:
        (r,) = postings.plan(
            scope, [t], {4: share}, budget=1000, margin=2.0, cap=1.0, widen_below=0.3,
            widen_max=8.0, cut_ranges=64, withholding=(),
        ).reads  # fmt: skip
        return r.key

    assert key(0.5) == key(1.0)
    assert key(0.1) / key(1.0) == pytest.approx(3.0, rel=1e-6)
    assert key(0.01) / key(1.0) == pytest.approx(8.0, rel=1e-6)


def test_each_namespace_widens_by_the_callers_share_of_it_alone() -> None:
    t = postings.term_id("alpha")
    held = TermStats(5, ((0, 0, 1 << 40),))
    scope = ScopeStats(100, 1000, {t: {1: held, 2: held, 3: held}}, (1, 2, 3), {})

    def keys(shares: dict[int, float]) -> dict[int, int]:
        plan = postings.plan(
            scope, [t], shares, budget=1000, margin=2.0, cap=1.0, widen_below=0.3, widen_max=8.0,
            cut_ranges=64, withholding=(),
        )  # fmt: skip
        return {r.ns_id: r.key for r in plan.reads}

    full = keys({1: 1.0, 2: 1.0, 3: 1.0})[1]
    # A reader of all of namespace 1 and a fiftieth of namespace 2: 2 alone widens, to the
    # most; 3, whose share was not counted, reads the most too.
    found = keys({1: 1.0, 2: 0.02})
    assert found[1] == full
    assert found[2] / full == pytest.approx(8.0, rel=1e-6)
    assert found[3] / full == pytest.approx(8.0, rel=1e-6)
    # A namespace a term holds no counts of reads its own widened target.
    new = postings.term_id("new")
    plan = postings.plan(
        scope, [new], {1: 1.0, 2: 0.1}, budget=1000, margin=2.0, cap=1.0, widen_below=0.3,
        widen_max=8.0, cut_ranges=64, withholding=(),
    )  # fmt: skip
    assert [(r.ns_id, r.limit) for r in plan.reads] == [(1, 2000), (2, 6000), (3, 16000)]


def test_the_leg_binds_whole_reads_by_namespace_set_in_arrays_and_each_cut_read_as_a_range() -> (
    None
):
    reads = [
        TermRead(1, 7, 3, 1 << 63),
        TermRead(2, 7),
        TermRead(1, 9),
        TermRead(2, 12),
        # A cut whose target ends where a level ends: its own range all the same, below the
        # next level, beside another namespace's whole read of the term.
        TermRead(2, 9, 41),
        TermRead(2, 8, 6, 5),
        TermRead(1, 11, limit=400),
        TermRead(2, 11, limit=900),
        # A namespace on another shard: none of its reads is in this shard's statement.
        TermRead(5, 7, 2, 1 << 62),
        TermRead(5, 9),
        TermRead(5, 11, limit=400),
    ]
    # The candidate statement's lexical arm, under its bitmaps `_r0` and `_r1`.
    params: dict[str, Any] = {"org_id": 5}
    idfs = {7: 1.5, 8: 0.5, 9: 2.0, 10: 0.1, 11: 3.0, 12: 1.0}
    sql = search_store.lexical_sql(params, [1, 2], reads, idfs, 200.0, 200)
    # The words read whole in one set of namespaces are one condition, their terms and the
    # set elements of two bound arrays: 7 and 12 in namespace 2, 9 in namespace 1.
    whole = "(term IN _wt[{g}] AND ns_id IN _wn[{g}])"
    assert whole.format(g=1) in sql and whole.format(g=2) in sql and "_wt[3]" not in sql
    assert (params["x_whole_terms"], params["x_whole_ns"]) == ([[7, 12], [9]], [[2], [1]])
    assert "transform(ns_id" not in sql
    # Reads cut at a level, within the setting's ranges, are one range each, by term, their
    # values elements of four bound arrays.
    cut = (
        "(term = _ut[{j}] AND ns_id IN _un[{j}] AND (level < _ul[{j}][-1] "
        "OR level = _ul[{j}][-1] AND doc_key8 < _uk[{j}][-1]))"
    )
    assert all(cut.format(j=j) in sql for j in (1, 2, 3)) and "_un[4]" not in sql
    assert (params["x_run_term"], params["x_run_ns"]) == ([7, 8, 9], [[1], [2], [2]])
    assert (params["x_run_level"], params["x_run_key"]) == ([[3], [6], [41]], [[1 << 63], [5], [0]])
    # The limited reads are one branch, each term's best postings in each of its namespaces
    # to the largest limit.
    assert (
        "AND (ns_id, term) IN {x_limited:Array(Tuple(UInt64, UInt64))} "
        "ORDER BY level, doc_key8 LIMIT {x_limit:UInt32} BY ns_id, term"
    ) in sql
    assert (params["x_limited"], params["x_limit"]) == ([(1, 11), (2, 11)], 900)
    readable = vector_codes.readable_term([1, 2])
    assert sql.count(" UNION ALL ") == 1 and sql.count(readable) == 2
    # The branch checks the bitmaps of its own namespaces alone.
    one = search_store.lexical_sql({"org_id": 5}, [1, 2], [TermRead(2, 11, limit=5)], idfs, 2.0, 9)
    assert "AND bitmapContains(_r1, group_index) AND (ns_id, term) IN" in one
    assert one.count(readable) == 1
    # The IDFs of the words the shard reads alone: 10 reads nothing there.
    assert params["x_terms"] == [7, 8, 9, 11, 12]
    assert params["x_idfs"] == [1.5, 0.5, 2.0, 3.0, 1.0]
    # As many bound values whatever the namespaces and the words: arrays, not a value a
    # range or a word.
    many = [TermRead(ns, t, 3, 9) for ns in range(1, 401) for t in (7, 8, 9)]
    many += [TermRead(ns, t) for ns in range(1, 401) for t in range(100, 1100)]
    bound: dict[str, Any] = {"org_id": 5}
    search_store.lexical_sql(bound, list(range(1, 401)), many, idfs, 200.0, 200)
    assert len(bound) < 20 and len(bound["x_whole_terms"]) == 1
    # And the setting's ranges of cut reads, however many there are.
    assert len(bound["x_run_term"]) == settings.knowledge_content_lexical_cut_ranges
    assert "AND (0)" in search_store.lexical_sql({"org_id": 5}, [1], [], {}, 0.0, 10)


def test_the_plan_reads_its_settings_when_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    t = postings.term_id("alpha")
    scope = ScopeStats(100, 1000, {t: {1: TermStats(5, ((0, 0, 1 << 40),))}}, (1,), {})
    s = content_bm25.settings
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    monkeypatch.setattr(s, "knowledge_content_lexical_read_margin", 2.0)
    monkeypatch.setattr(s, "knowledge_content_lexical_df_share_cap", 0.1)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.3)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 8.0)

    def key(share: float) -> int:
        (r,) = content_bm25.lexical_plan(scope, [t], {1: share}).reads
        return r.key

    full = key(1.0)
    assert full == int(2000 / (1 << 40) * _KEYS)
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 3000)
    assert key(1.0) / full == pytest.approx(3.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    assert key(0.1) / full == pytest.approx(3.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 2.0)
    assert key(0.1) / full == pytest.approx(2.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.15)
    assert key(0.1) / full == pytest.approx(1.5, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_read_margin", 1.0)
    assert key(1.0) / full == pytest.approx(0.5, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_df_share_cap", 0.01)
    assert content_bm25.lexical_plan(scope, [t], {1: 1.0}).reads == ()


# -- the query's pairs --------------------------------------------------------------------


def _pair(first: str, second: str) -> postings.QueryPair:
    return postings.QueryPair(
        postings.term_id(f"{first} {second}"), postings.term_id(first), postings.term_id(second)
    )


def test_a_querys_pairs_are_its_adjacent_terms_each_once_as_a_writer_pairs_a_chunk() -> None:
    # "of" is no term: it is dropped before pairing, so "season america" is a pair and no
    # pair holds it.
    found = content_bm25.query_pairs("Who founded the season of America?")
    assert found == [
        _pair("who", "founded"),
        _pair("founded", "the"),
        _pair("the", "season"),
        _pair("season", "america"),
    ]
    # A repeated pair once, in the order it first comes.
    assert content_bm25.query_pairs("red fox, red fox and red") == [
        _pair("red", "fox"),
        _pair("fox", "red"),
        _pair("fox", "and"),
        _pair("and", "red"),
    ]
    assert content_bm25.query_pairs("one") == [] and content_bm25.query_pairs("") == []
    # Each id is the one the writer stores for the same text.
    text = "Who founded the season of America?"
    chunk = postings.Chunk(0, text)
    _, written = postings.posting_rows(
        org_id=1, ns_id=2, doc_key=bytes(16), content_version=3, group_index=1, chunks=[chunk]
    )
    assert [p.term for p in content_bm25.query_pairs(text)] == [p.term for p in written]


# -- the plan with pairs ------------------------------------------------------------------

ALPHA, BETA, GAMMA = (postings.term_id(w) for w in ("alpha", "beta", "gamma"))
# Alpha's list in namespace 1 is one level of 2^40 postings, so its read's key is in
# proportion to its target; beta has no statistics, so it is read to a limit of its target.
_HELD = TermStats(5, ((0, 0, 1 << 40),))


def _pairs_scope(slices: dict[tuple[int, int], int] | None = None) -> ScopeStats:
    """Namespace 1 over shards 1 and 2 and namespace 2 on shard 2: alpha in 5 chunks of
    namespace 1, beta in none counted yet, gamma in 200 of the 1,000, past the cap."""
    held = {ALPHA: {1: _HELD}, GAMMA: {1: TermStats(200, ((0, 0, 200),))}}
    slices = slices or {(1, 1): 300, (1, 2): 300, (2, 2): 400}
    return ScopeStats(1000, 100_000, held, tuple(sorted({ns for ns, _ in slices})), slices)


def _pair_plan(
    scope: ScopeStats,
    terms: Sequence[int],
    pairs: Sequence[postings.QueryPair],
    shares: dict[int, float] | None = None,
    max_pair_reads: int = 12,
    *,
    cut_ranges: int = 64,
    withholding: Collection[int] = (),
) -> Any:
    return postings.plan(
        scope,
        terms,
        shares or dict.fromkeys(scope.namespaces, 1.0),
        budget=1000,
        margin=2.0,
        cap=0.1,
        widen_below=0.3,
        widen_max=8.0,
        cut_ranges=cut_ranges,
        withholding=withholding,
        query_pairs=pairs,
        max_pair_reads=max_pair_reads,
    )


def _target(read: TermRead) -> float:
    """The postings `read` aims at in its namespace: its limit, or alpha's key's share of
    its one level."""
    if read.limit is not None:
        return read.limit
    assert read.term == ALPHA and read.level == 0
    return read.key / _KEYS * (1 << 40)


def test_the_plans_targets_with_pairs_sum_to_its_targets_without_them() -> None:
    scope = _pairs_scope()
    terms = [ALPHA, BETA, GAMMA]
    pairs = [_pair("alpha", "beta"), _pair("beta", "gamma"), _pair("alpha", "beta")]
    without = _pair_plan(scope, terms, [])
    plan = _pair_plan(scope, terms, pairs)
    # Alpha's read is cut in namespace 1 alone, so it alone reads the pairs: u = 2 words
    # under the cap, p = 2 pairs, each word aims at 2,000 × 2 / 4 there. Namespace 2 reads
    # its words whole at their whole target.
    assert [(r.ns_id, round(_target(r))) for r in plan.reads] == [
        (1, 1000), (2, 2000), (1, 1000), (2, 2000)
    ]  # fmt: skip
    assert all(_target(r) == pytest.approx(2000, abs=1) for r in without.reads)
    # Each pair once, its limit on each of the namespace's two shards its share of the
    # namespace's target.
    assert sorted(plan.pair_reads) == sorted(PairRead(1, p.term, 500) for p in pairs[:2])
    spread = {1: 2, 2: 1}
    with_pairs = sum(map(_target, plan.reads)) + sum(
        r.limit * spread[r.ns_id] for r in plan.pair_reads
    )
    assert with_pairs == pytest.approx(sum(map(_target, without.reads)), abs=len(plan.reads))
    # Gamma, past the cap, still reads nothing and keeps its IDF; the statistics are the
    # words' alone.
    assert {r.term for r in plan.reads} == {ALPHA, BETA}
    assert plan.summed == without.summed and set(plan.summed.idfs) == {ALPHA, BETA, GAMMA}
    assert plan.cut == without.cut == {1}
    # A narrow reader widens its pairs' reads as its words'.
    narrow = _pair_plan(scope, terms, pairs, {1: 0.1, 2: 1.0})
    assert [r.limit for r in narrow.pair_reads] == [1500, 1500]


def _held(chunks: int, count: int) -> TermStats:
    """A term in `chunks` chunks of a namespace, `count` postings at level 0."""
    return TermStats(chunks, ((0, 0, count),))


def _namespaces_scope(cut: dict[int, int], whole: int = 0, rows: int = 100) -> ScopeStats:
    """Namespaces on shard 1: of each namespace `ns` of `cut`, its first `cut[ns]` of alpha,
    beta and gamma past any target and the rest of the three read whole, and `rows` + `ns`
    counted chunks; and `whole` more namespaces that read all three whole."""
    small = range(1000, 1000 + whole)
    held: dict[int, dict[int, TermStats]] = {t: {} for t in (ALPHA, BETA, GAMMA)}
    for ns, n in cut.items():
        for i, t in enumerate((ALPHA, BETA, GAMMA)):
            held[t][ns] = _held(1, 1 << 40 if i < n else 10)
    for ns in small:
        for t in held:
            held[t][ns] = _held(1, 10)
    slices = {(ns, 1): rows + ns for ns in [*cut, *small]}
    return ScopeStats(100_000, 10**7, held, tuple(sorted(n for n, _ in slices)), slices)


THREE = [_pair("alpha", "beta"), _pair("beta", "gamma"), _pair("gamma", "alpha")]


def test_a_deep_namespace_beside_a_hundred_small_ones_keeps_all_its_pairs() -> None:
    scope = _namespaces_scope({1: 3}, whole=100)
    plan = _pair_plan(scope, [ALPHA, BETA, GAMMA], THREE)
    # Only the deep namespace's words are cut: it reads every pair, at u / (u + p) of its
    # words' target, and the 100 namespaces whose words are read whole read none, at their
    # whole target.
    assert sorted(plan.pair_reads) == sorted(PairRead(1, p.term, 1000) for p in THREE)
    assert {r.ns_id for r in plan.reads if r.limit is None and r.level is None} == set(
        range(1000, 1100)
    )
    assert plan.cut == {1}
    # The pairs' rows on the shard come from the deep namespace alone, so a pair read whole
    # weighs against its 101 counted chunks, not the shard's 115,051.
    assert plan.pair_chunks == {1: dict.fromkeys((p.term for p in THREE), 101)}


def test_the_pair_reads_go_to_the_most_cut_namespaces_first_within_the_setting() -> None:
    # Namespace 1 cuts two words, 2 and 3 one each, 3 with more counted chunks than 2.
    scope = _namespaces_scope({1: 2, 2: 1, 3: 1})
    plan = _pair_plan(scope, [ALPHA, BETA, GAMMA], THREE, max_pair_reads=4)
    taken = Counter(r.ns_id for r in plan.pair_reads)
    # Namespace 1 takes its three pairs, 3 the one left, and 2 none: the words there keep
    # their whole target.
    assert taken == {1: 3, 3: 1}
    # Each pair weighs against the chunks of the namespaces that read it: of three equally
    # rare pairs, the query's first those of 1 and 3, the other two those of 1 alone.
    assert plan.pair_chunks == {
        1: {THREE[0].term: 101 + 103, THREE[1].term: 101, THREE[2].term: 101}
    }
    cut = {r.ns_id: round(_target(r)) for r in plan.reads if r.term == ALPHA}
    assert cut == {1: 2000 * 3 // 6, 2: 2000, 3: 2000 * 3 // 4}
    # However many namespaces are cut, the shard's statement holds no more than the setting.
    many = _namespaces_scope(dict.fromkeys(range(1, 41), 3))
    assert len(_pair_plan(many, [ALPHA, BETA, GAMMA], THREE).pair_reads) == 12


def _deep_scope(
    namespaces: int, words: Sequence[int], chunks: Sequence[int] | None = None
) -> ScopeStats:
    """`namespaces` namespaces on shard 1, each holding every one of `words` past any
    target, so each word's read is cut in each, the `i`th word in `chunks[i]` chunks of each
    namespace (one by default)."""
    ns_ids = list(range(1, namespaces + 1))
    held = {
        t: dict.fromkeys(ns_ids, _held(chunks[i] if chunks else 1, 1 << 40))
        for i, t in enumerate(words)
    }
    slices = {(ns, 1): 1000 for ns in ns_ids}
    return ScopeStats(1000 * namespaces, 10**5 * namespaces, held, tuple(ns_ids), slices)


def _spare(count: int) -> list[int]:
    return [postings.term_id(f"spare{i}") for i in range(count)]


def _nodes(
    scope: ScopeStats,
    reads: Sequence[TermRead],
    pair_reads: Sequence[PairRead] = (),
    *,
    ranges: int,
    withholding: Collection[int] = (),
) -> int:
    """The nodes the plan counts in shard 1's statement of `reads` and `pair_reads`, its cut
    reads in at most `ranges` ranges."""
    found = postings.statement_nodes(
        scope, reads, pair_reads, ranges={1: ranges, 2: ranges}, withholding=withholding
    )
    return found[1]


def test_the_plan_drops_the_commonest_words_past_a_shards_syntax_budget() -> None:
    # 160 words cut in each of 240 namespaces, each withholding a copy source, a range a
    # word past the setting's ranges: the words come in pairs of one document frequency, the
    # commoner pairs last in the query but for the first two words, the commonest.
    words = _spare(160)
    chunks = [100, 100, *(1 + i // 2 for i in range(158))]
    scope = _deep_scope(240, words, chunks)
    held = set(scope.namespaces)
    plan = _pair_plan(scope, words, [], max_pair_reads=0, withholding=held)
    rarest = sorted(range(160), key=lambda i: chunks[i])
    kept = [words[i] for i in rarest[: 160 - plan.dropped]]
    assert 0 < plan.dropped < 160 and plan.bound == "ast"
    # The rarest kept, rarest first and the query's order between equals, each read in every
    # namespace.
    assert list(plan.kept) == kept
    assert [r.term for r in plan.reads][::240] == [t for t in words if t in kept]
    assert words[0] not in kept and words[1] not in kept
    # A dropped word keeps its IDF in the statistics, as a word past the cap does.
    assert plan.summed == postings.summed(scope, words)
    # The statement holds the budget, and would pass it with the next word at a range a
    # word.
    assert _nodes(scope, plan.reads, ranges=plan.ranges[1], withholding=held) <= (
        postings.STATEMENT_NODES
    )
    nxt = words[rarest[160 - plan.dropped]]
    more = [*plan.reads, *(TermRead(ns, nxt, 0, 1 << 62) for ns in scope.namespaces)]
    assert _nodes(scope, more, ranges=1, withholding=held) > postings.STATEMENT_NODES
    # A word past the cap is no dropped one.
    common = postings.term_id("common")
    past = replace(scope, terms={**scope.terms, common: {1: _held(10**6, 10)}})
    again = _pair_plan(past, [*words, common], [], max_pair_reads=0, withholding=held)
    assert again.dropped == plan.dropped


def _fifths(namespaces: int, words: Sequence[int], names: Sequence[int]) -> ScopeStats:
    """`namespaces` namespaces over shards 1 and 2: the `i`th of `words` in `1 + i` chunks
    of each, past any target, but in those whose id is `i` modulo 5, whose statistics hold
    none of it, so it is cut in four namespaces of five and read to a limit in the fifth;
    and each of `names` in one chunk of each, read whole."""
    ns_ids = list(range(1, namespaces + 1))
    held = {
        t: {ns: _held(1 + i, 1 << 40) for ns in ns_ids if ns % 5 != i % 5}
        for i, t in enumerate(words)
    }
    held |= {t: dict.fromkeys(ns_ids, _held(1, 10)) for t in names}
    slices = {(ns, shard): 500 for ns in ns_ids for shard in (1, 2)}
    return ScopeStats(1000 * namespaces, 10**5 * namespaces, held, tuple(ns_ids), slices)


def test_a_word_past_a_shards_ranges_takes_them_down_before_any_word_is_dropped() -> None:
    # 240 namespaces each withholding a copy source, at the cut ranges' cap: five query
    # words, each cut in four namespaces of five and read to a limit in the fifth, eleven
    # names' words read whole in each, and the query's four pairs at the setting's cap.
    words, names = _spare(5), [postings.term_id(f"name{i}") for i in range(11)]
    scope = _fifths(240, words, names)
    held = set(scope.namespaces)
    pairs = [_pair(f"spare{i}", f"spare{i + 1}") for i in range(4)]
    plan = _pair_plan(scope, [*words, *names], pairs, cut_ranges=128, withholding=held)
    # Every word is read and the pair reads take the setting's cap, in fewer ranges.
    assert plan.dropped == 0 and set(plan.kept) == {*words, *names}
    assert len(plan.pair_reads) == 12
    assert set(plan.ranges) == {1, 2} and all(r < 128 for r in plan.ranges.values())
    found = postings.statement_nodes(
        scope, plan.reads, plan.pair_reads, ranges=plan.ranges, withholding=held
    )
    assert all(n <= postings.STATEMENT_NODES for n in found.values())
    # So is one word cut in every namespace, which at the cap's ranges passes the budget.
    one = _deep_scope(240, words[:1])
    alone = _pair_plan(one, words[:1], [], cut_ranges=128, withholding=held)
    assert alone.dropped == 0 and alone.ranges[1] < 128
    assert _nodes(one, alone.reads, ranges=128, withholding=held) > postings.STATEMENT_NODES


def test_a_word_no_ranges_hold_is_dropped_and_a_commoner_one_is_still_read() -> None:
    # 240 namespaces each withholding a copy source: 116 rare words cut in each, a range a
    # word past the setting's ranges, more than the budget holds, then a commoner word read
    # whole in each, one condition more.
    words = _spare(116)
    common = postings.term_id("common")
    scope = _deep_scope(240, words)
    scope = replace(
        scope, terms={**scope.terms, common: dict.fromkeys(scope.namespaces, _held(2, 10))}
    )
    plan = _pair_plan(
        scope, [*words, common], [], max_pair_reads=0, withholding=set(scope.namespaces)
    )
    assert 0 < plan.dropped and common in plan.kept and plan.kept[-1] == common


def test_a_trimmed_plan_reads_its_rarest_words_and_an_unpaired_one_each_at_its_own_target() -> None:
    # Namespace 1 cuts its three words, so it reads the query's three pairs and its words
    # take a share of each target less.
    scope = _namespaces_scope({1: 3})
    plan = _pair_plan(scope, [ALPHA, BETA, GAMMA], THREE)
    assert plan.pair_reads and set(plan.reads) != set(plan.word_reads)
    two = postings.trimmed(plan, 2, "value")
    assert two.kept == plan.kept[:2] and two.dropped == 1 and two.bound == "value"
    assert {r.term for r in two.reads} == set(two.kept) and two.pair_reads == plan.pair_reads
    bare = postings.unpaired(two)
    assert (bare.pair_reads, bare.rarer_idfs, bare.pair_chunks) == ((), {}, {})
    # Each word it reads at its target with the pair-reads setting at 0.
    off = _pair_plan(scope, [ALPHA, BETA, GAMMA], THREE, max_pair_reads=0)
    assert set(bare.reads) == {r for r in off.reads if r.term in two.kept}
    # Trimmed to all its words, it drops none.
    assert postings.trimmed(plan, 3, "value").bound == ""


def test_the_plan_reads_every_word_of_a_long_query_in_one_namespace() -> None:
    # 450 words in one namespace read whole, or to a limit where the statistics hold none:
    # no cut read, so no word is dropped.
    words = _spare(450)
    whole = ScopeStats(1000, 10**5, {t: {1: _held(1, 10)} for t in words}, (1,), {(1, 1): 1000})
    for scope in (whole, replace(whole, terms={})):
        plan = _pair_plan(scope, words, [])
        assert plan.dropped == 0 and len(plan.reads) == 450 and plan.bound == ""


def test_the_pair_reads_take_the_room_the_words_leave() -> None:
    # One namespace whose words are each cut, a range each: the more words, the fewer pair
    # reads, and the words come first.
    words = _spare(900)
    scope = _deep_scope(1, words)
    pairs = [_pair(f"spare{i}", f"spare{i + 1}") for i in range(899)]
    taken = []
    for count in (100, 850, 900):
        plan = _pair_plan(scope, words[:count], pairs[: count - 1], max_pair_reads=12)
        taken.append(len(plan.pair_reads))
        nodes = _nodes(scope, plan.reads, plan.pair_reads, ranges=plan.ranges[1])
        assert nodes <= postings.STATEMENT_NODES
        # One pair read more passes the budget, or the setting's are all read.
        more = [*plan.pair_reads, PairRead(1, pairs[-1].term, 10)]
        over = _nodes(scope, plan.reads, more, ranges=1) > postings.STATEMENT_NODES
        assert taken[-1] == 12 or over
    assert taken[0] == 12 and 0 < taken[1] < 12 and taken[2] == 0
    assert _pair_plan(scope, words, pairs, max_pair_reads=12).dropped > 0


def test_a_namespace_that_subtracts_no_source_leaves_the_words_more_room() -> None:
    # 240 namespaces at the cut ranges' cap: a bitmap that subtracts no withheld source
    # takes less of the statement, so more words are read.
    words = _spare(160)
    scope = _deep_scope(240, words)
    widest = _pair_plan(scope, words, [], cut_ranges=128, withholding=set(scope.namespaces))
    plain = _pair_plan(scope, words, [], cut_ranges=128)
    assert widest.bound == "ast" and plain.dropped < widest.dropped


def test_a_shard_past_the_budget_with_no_read_is_lost_and_bounds_no_word() -> None:
    # Shard 2 holds more namespaces than its statement's budget allows whatever it reads;
    # shard 1's one namespace still reads every word.
    words = _spare(5)
    slices = {(1, 1): 100, **{(ns, 2): 100 for ns in range(2, 502)}}
    held = {t: {1: _held(1, 1 << 40)} for t in words}
    scope = ScopeStats(10**5, 10**7, held, tuple(sorted(ns for ns, _ in slices)), slices)
    assert _nodes(scope, [], ranges=64) <= postings.STATEMENT_NODES
    plan = _pair_plan(scope, words, [])
    assert plan.lost == {2} and set(plan.ranges) == {1}
    assert plan.dropped == 0 and {r.term for r in plan.reads} == set(words)


def test_a_namespace_short_of_room_for_every_pair_reads_the_rarest_first() -> None:
    # What is the capital of France: "what" and "the" past the cap, France in fewer chunks
    # than capital, each read cut.
    what, the, capital, france = (postings.term_id(w) for w in ("what", "the", "capital", "france"))
    held = {
        what: {1: _held(500, 1 << 40)},
        the: {1: _held(600, 1 << 40)},
        capital: {1: _held(20, 1 << 40)},
        france: {1: _held(10, 1 << 40)},
    }
    scope = ScopeStats(1000, 100_000, held, (1,), {(1, 1): 1000})
    pairs = content_bm25.query_pairs("what is the capital of france")
    assert [p.term for p in pairs] == [
        _pair(*words).term for words in (("what", "the"), ("the", "capital"), ("capital", "france"))
    ]
    terms = content_bm25.query_terms("what is the capital of france")
    one = _pair_plan(scope, terms, pairs, max_pair_reads=1)
    assert [r.term for r in one.pair_reads] == [_pair("capital", "france").term]
    two = _pair_plan(scope, terms, pairs, max_pair_reads=2)
    assert [r.term for r in two.pair_reads] == [
        _pair("capital", "france").term, _pair("the", "capital").term
    ]  # fmt: skip
    # The words share their target with the pairs read alone: 2 words, 1 pair.
    assert {r.limit for r in one.pair_reads} == {math.ceil(2000 * 2 / 3)}
    assert set(one.rarer_idfs) == {_pair("capital", "france").term}
    # Capital in fewer chunks than France is the rarer word of both "the capital" and
    # "capital france": the commoner word ranks them, so "the" comes last.
    held[capital], held[france] = {1: _held(10, 1 << 40)}, {1: _held(20, 1 << 40)}
    tied = ScopeStats(1000, 100_000, held, (1,), {(1, 1): 1000})
    one = _pair_plan(tied, terms, pairs, max_pair_reads=1)
    assert [r.term for r in one.pair_reads] == [_pair("capital", "france").term]
    two = _pair_plan(tied, terms, pairs, max_pair_reads=2)
    assert [r.term for r in two.pair_reads] == [
        _pair("capital", "france").term, _pair("the", "capital").term
    ]  # fmt: skip


def test_a_namespace_over_two_shards_takes_the_room_both_have() -> None:
    # Namespace 1 over shards 1 and 2, namespace 2 on shard 2 alone, both cutting alpha;
    # namespace 2 holds more chunks, so it takes its pairs first.
    held = {ALPHA: {1: _HELD, 2: _HELD}}
    scope = ScopeStats(1000, 100_000, held, (1, 2), {(1, 1): 10, (1, 2): 10, (2, 2): 500})
    plan = _pair_plan(scope, [ALPHA], THREE, max_pair_reads=4)
    assert Counter(r.ns_id for r in plan.pair_reads) == {2: 3, 1: 1}
    # Too little room for a pair on one of its shards: none there or anywhere.
    none = _pair_plan(scope, [ALPHA], THREE, max_pair_reads=3)
    assert Counter(r.ns_id for r in none.pair_reads) == {2: 3}


def test_the_plan_binds_each_pairs_rarer_word_idf_and_its_chunks_on_each_shard() -> None:
    scope = _pairs_scope()
    plan = _pair_plan(
        scope, [ALPHA, BETA, GAMMA], [_pair("alpha", "gamma"), _pair("beta", "alpha")]
    )
    # Alpha is in 5 chunks, gamma in 200, beta in none the statistics count yet.
    assert plan.rarer_idfs == {
        _pair("alpha", "gamma").term: bm25.idf(5, 1000),
        _pair("beta", "alpha").term: bm25.idf(0, 1000),
    }
    # Namespace 1 alone cuts a word and reads the pairs: each pair's chunks on each shard
    # are its own, not namespace 2's 400 on shard 2.
    paired = {_pair("alpha", "gamma").term: 300, _pair("beta", "alpha").term: 300}
    assert plan.pair_chunks == {1: paired, 2: paired}
    assert not set(plan.rarer_idfs) & set(plan.summed.idfs)


def test_a_query_whose_words_are_all_past_the_cap_reads_no_pair() -> None:
    scope = _pairs_scope()
    plan = _pair_plan(scope, [GAMMA], [_pair("gamma", "gamma")])
    assert plan.reads == plan.pair_reads == () and plan.rarer_idfs == {}
    # With no pair to read, the words read their whole target.
    alone = _pair_plan(scope, [ALPHA], [])
    assert [_target(r) for r in alone.reads] == pytest.approx([2000, 2000], abs=1)


def test_the_pair_reads_setting_at_0_plans_the_words_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _pairs_scope()
    terms, pairs = [ALPHA, BETA], [_pair("alpha", "beta")]
    shares = {1: 1.0, 2: 1.0}
    s = content_bm25.settings
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    monkeypatch.setattr(s, "knowledge_content_lexical_pair_reads", 12)
    on = content_bm25.lexical_plan(scope, terms, shares, pairs)
    assert on.pair_reads == (PairRead(1, pairs[0].term, 667),)
    monkeypatch.setattr(s, "knowledge_content_lexical_pair_reads", 0)
    off = content_bm25.lexical_plan(scope, terms, shares, pairs)
    assert off == content_bm25.lexical_plan(scope, terms, shares)
    assert off.pair_reads == () and off.rarer_idfs == {}


def test_a_scope_counts_each_slices_chunks_from_its_corpus_rows() -> None:
    def corpus(ns: int, shard: int, chunks: int) -> dict[str, Any]:
        row = {"ns_id": ns, "shard": shard, "term": CORPUS_TERM, "chunks": chunks}
        return {**row, "postings": 10 * max(chunks, 0), "refreshed_ms": 1}

    rows = [corpus(1, 1, 3), corpus(2, 1, 4), corpus(1, 2, 5), corpus(2, 2, -1)]
    read = content_bm25._read(rows, [(1, 1), (2, 1), (1, 2), (2, 2), (3, 3)], [], 0.0)
    # A delta not yet corrected counts no chunk, and a slice with no corpus row is not held.
    assert read.chunks == 12
    assert read.counted == {(1, 1): 3, (2, 1): 4, (1, 2): 5, (2, 2): 0}


def test_a_scopes_slices_are_each_namespace_on_each_of_its_shards() -> None:
    entries: Any = [
        SimpleNamespace(ns_id=4, shard_ids=lambda: (2, 1)),
        SimpleNamespace(ns_id=3, shard_ids=lambda: (1,)),
    ]
    assert content_bm25.slices(entries) == [(3, 1), (4, 1), (4, 2)]


# -- the shard's page statement -----------------------------------------------------------


def _ddl(table: str) -> str:
    """A content shard table as the content migrations leave it, less its settings, which
    hold the migration runner's placeholder."""
    return content_schema.tables()[table].render().split("\nSETTINGS ")[0]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_page_statement_picks_its_keys_on_the_shard_and_adds_each_namespaces_corpus_row() -> (
    None
):
    # In one hour namespace 1 of org 5 changed its corpus row and more terms than a page
    # holds, one of them no longer counted; namespace 2 is being dropped; org 6's namespace
    # is active and its corpus row did not change.
    page, n = content_term_stats.PAGE, content_term_stats.PAGE + 500
    at = "'2000-01-01 00:00:00'"
    setup = [
        _ddl("term_df"),
        _ddl("placement"),
        _ddl("term_changes"),
        "INSERT INTO term_df VALUES (5, 1, 0, 0, 3, 9), (5, 2, 0, 0, 1, 3), (5, 2, 11, 5, 1, 1), "
        "(6, 1, 0, 0, 1, 1)",
        f"INSERT INTO term_df SELECT 5, 1, number + 10, number % 1000, 1, 2 FROM numbers({n}) "
        "WHERE number != 10",
        "INSERT INTO placement (org_id, ns_id, generation, state, cell, org, namespace) VALUES "
        "(5, 1, 1, 'active', 0, 'a', 'one'), (5, 2, 1, 'dropping', 0, 'a', 'two'), "
        "(6, 1, 1, 'active', 0, 'b', 'one')",
        f"INSERT INTO term_changes VALUES (5, 1, 0, {at}), (5, 2, 11, {at}), (6, 1, 11, {at})",
        f"INSERT INTO term_changes SELECT 5, 1, number + 10, {at} FROM numbers({n})",
    ]
    partition = "946684800"  # the hour's start, as `term_changes` partitions it

    def keyed(key: tuple[int, int, int], **more: Any) -> dict[str, Any]:
        return {"partition": partition, "org_id": key[0], "ns_id": key[1], "term": key[2], **more}

    first = clickhouse_local.run(setup, store.PAGE_SQL, keyed(store.START, page=page))
    assert [int(r["paged"]) for r in first] == [1] * page
    assert (first[0]["term"], first[0]["chunks"], first[0]["postings"]) == (0, 3, 9)
    assert first[0]["crossings"] == [[0, 0, 9]]
    gone = next(r for r in first if r["term"] == 20)
    assert (gone["chunks"], gone["postings"], gone["crossings"]) == (0, 0, [])
    assert {(r["org"], r["namespace"]) for r in first} == {("a", "one")}
    last = (5, 1, int(first[-1]["term"]))
    rest = clickhouse_local.run(setup, store.PAGE_SQL, keyed(last, page=page))
    # The rest of namespace 1 after its corpus row, which the page adds, then namespace 2,
    # whose placement is not active, then org 6's, with its corpus row.
    assert [(r["org_id"], r["ns_id"], r["term"], r["paged"]) for r in rest[:2]] == [
        (5, 1, 0, 0),
        (5, 1, last[2] + 1, 1),
    ]
    assert sum(int(r["paged"]) for r in rest) == n + 3 - page
    two = [(r["term"], r["org"]) for r in rest if (r["org_id"], r["ns_id"]) == (5, 2)]
    assert two == [(0, ""), (11, "")]
    assert [(r["term"], r["org"], r["chunks"]) for r in rest[-2:]] == [(0, "b", 1), (11, "b", 0)]
    left = clickhouse_local.run(
        setup, store._LEFT, keyed(last, last_org_id=6, last_ns_id=1, last=11)
    )
    assert left == [{"org_id": 5, "ns_id": 2}]


# -- the refresh --------------------------------------------------------------------------

# The fake shard's hours: each partition's hour, in seconds, `NOW` the current one, which
# has not settled.
NOW = 10**9


class Shard:
    """A content shard: its `term_df` rows, its `term_changes` by hour and its `placement`
    rows, answering the refresh's statements."""

    def __init__(self, clock: ManualClock | None = None) -> None:
        # (org_id, ns_id, term, level, chunks, postings)
        self.term_df: list[tuple[int, int, int, int, int, int]] = []
        # hour -> {(org_id, ns_id, term)}
        self.changes: dict[int, set[tuple[int, int, int]]] = {}
        self.placement: dict[tuple[int, int], content_placement.Placed] = {}
        self.pages = 0
        self.dropped: list[int] = []
        self.fail_drop = False
        self.clock = clock
        # Seconds each page takes on `clock`.
        self.page_s = 0.0
        # Called after each page is read: the placement may change before its write.
        self.after_page: Any = None

    def place(self, org: str, org_id: int, ns_id: int, state: str = "active") -> None:
        self.placement[org_id, ns_id] = content_placement.Placed(
            org_id, ns_id, 1, state, 0, org, f"ns{ns_id}"
        )

    def count(
        self,
        hour: int,
        org_id: int,
        ns_id: int,
        rows: dict[tuple[int, int], int],
        *,
        counted: bool = True,
    ) -> None:
        """A writer's delta: (term, level) -> postings, each a counted chunk, and its corpus
        row. Uncounted postings, an access-listed document's, add no chunk and no corpus
        row."""
        for (term, level), n in rows.items():
            self.term_df.append((org_id, ns_id, term, level, n if counted else 0, n))
            self.changes.setdefault(hour, set()).add((org_id, ns_id, term))
        if counted:
            self.term_df.append((org_id, ns_id, CORPUS_TERM, 0, sum(rows.values()), 0))
            self.changes[hour].add((org_id, ns_id, CORPUS_TERM))

    def _counts(self, key: tuple[int, int, int]) -> dict[str, Any]:
        rows = [r for r in self.term_df if r[:3] == key]
        by_level: Counter[int] = Counter()
        for r in rows:
            by_level[r[3]] += r[5]
        levels = [lv for lv, n in by_level.items() for _ in range(max(n, 0))]
        return {
            "chunks": sum(r[4] for r in rows),
            "postings": sum(r[5] for r in rows),
            "crossings": list(_crossings(levels)) if levels else [],
        }

    def _names(self, org_id: int, ns_id: int) -> tuple[str, str]:
        p = self.placement.get((org_id, ns_id))
        return (p.org, p.namespace) if p and p.state == "active" and p.org else ("", "")

    def _page(self, p: dict[str, Any]) -> list[dict[str, Any]]:
        """`PAGE_SQL`: the keys after the cursor, a page of them, and the corpus row of each
        namespace the page holds but does not start."""
        after = (p["org_id"], p["ns_id"], p["term"])
        keys = sorted(k for k in self.changes[int(p["partition"])] if k > after)[: p["page"]]
        wanted = {k: 1 for k in keys}
        for o, n in {(o, n) for o, n, _ in keys}:
            wanted.setdefault((o, n, CORPUS_TERM), 0)
        return [
            {
                "org_id": k[0],
                "ns_id": k[1],
                "term": k[2],
                "paged": paged,
                **dict(zip(("org", "namespace"), self._names(k[0], k[1]), strict=True)),
                **self._counts(k),
            }
            for k, paged in sorted(wanted.items())
        ]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        p = params or {}
        if sql == store._HOURS:
            return [{"partition": str(h), "start": h} for h in sorted(self.changes) if h < NOW]
        if sql == store.PAGE_SQL:
            self.pages += 1
            if self.clock:
                self.clock.advance(self.page_s)
            rows = self._page(p)
            if self.after_page:
                self.after_page()
            return rows
        if sql == store._LEFT:
            after = (p["org_id"], p["ns_id"], p["term"])
            last = (p["last_org_id"], p["last_ns_id"], p["last"])
            keys = self.changes[int(p["partition"])]
            spaces = {(o, n) for o, n, t in keys if after < (o, n, t) <= last}
            return [{"org_id": o, "ns_id": n} for o, n in spaces if not self._names(o, n)[0]]
        raise AssertionError(sql)

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        p = params or {}
        hour = int(p["partition"])
        if sql == store._DROP:
            if self.fail_drop:
                raise RuntimeError("the shard went away")
            self.changes.pop(hour)
            self.dropped.append(hour)
            return
        key = (p["org_id"], p["ns_id"], p["term"])
        if sql == store._CARRY_REST:
            moved = {k for k in self.changes[hour] if k > key}
            self.changes.setdefault(hour + 1, set()).update(moved)
        elif sql == store._CARRY_ORGS:
            moved = {k for k in self.changes[hour] if k[0] in p["orgs"] and k <= key}
            self.changes.setdefault(NOW, set()).update(moved)
        else:
            raise AssertionError(sql)


class Cell:
    """The cell's `loom.content_term_stats`: the latest row of each key, in write order;
    `FINAL` leaves out a deleted one."""

    def __init__(self) -> None:
        self.rows: dict[tuple[int, int, int, int], dict[str, Any]] = {}
        self.written: list[tuple[int, int]] = []
        self.reads = 0
        self.inserts = 0
        self.clock = 1_000

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **k: Any) -> None:
        assert table == store.TABLE
        self.inserts += 1
        self.clock += 1
        for r in rows:
            self.rows[r["org_id"], r["term"], r["ns_id"], r["shard"]] = {
                **r,
                "refreshed": self.clock,
            }
            self.written.append((r["ns_id"], r["term"]))

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        assert sql == store._TAKE_BACK
        slice_ = (params["org_id"], params["ns_id"], params["shard"])
        self.rows = {k: r for k, r in self.rows.items() if (k[0], k[2], k[3]) != slice_}

    async def query_all(self, sql: str, params: dict[str, Any], **kwargs: Any) -> list[Any]:
        assert sql == store._SCOPE
        self.reads += 1
        data = kwargs["external_data"].files[0].data.decode()
        slices = {tuple(int(x) for x in line.split("\t")) for line in data.splitlines()}
        return [
            {**r, "refreshed_ms": r["refreshed"]}
            for (org_id, term, ns_id, shard), r in self.rows.items()
            if org_id == params["org_id"]
            and term in params["terms"]
            and (ns_id, shard) in slices
            and not r["is_deleted"]
        ]

    def counts(self) -> dict[tuple[int, int], tuple[int, int, list[Any]]]:
        """The rows `FINAL` reads, by (ns_id, term)."""
        return {
            (ns_id, term): (r["chunks"], r["postings"], r["crossings"])
            for (_, term, ns_id, _), r in self.rows.items()
            if not r["is_deleted"]
        }


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    clock = ManualClock(t=0.0)
    shard, cell = Shard(clock), Cell()
    refused: list[str] = []

    async def client(shard_id: int) -> Shard:
        assert shard_id == 1
        return shard

    async def work_refused() -> list[str]:
        return refused

    async def serving_shards() -> list[int]:
        return [1]

    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(content_directory, "serving_shards", serving_shards)
    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, r: org not in (r or ()))
    monkeypatch.setattr(ch, "get_client", lambda: cell)
    monkeypatch.setattr(content_term_stats, "time", clock)
    monkeypatch.setattr(pass_context, "time", clock)
    content_bm25.reset_cache()
    yield SimpleNamespace(shard=shard, cell=cell, refused=refused, clock=clock)
    content_bm25.reset_cache()


A, B, C = (postings.term_id(w) for w in ("alpha", "beta", "gamma"))


async def _pass(
    clock: ManualClock | None = None, seconds: float = 0.0, shards: list[int] | None = None
) -> tuple[content_term_stats.Result, pass_context.PassContext]:
    """A supervised pass over `shards`, of `seconds` on `clock` (no end with no clock): its
    result and context."""
    ctx = pass_context.begin("content_term_stats")
    if clock is not None:
        ctx.deadline_at = clock.monotonic() + seconds
    try:
        return await content_term_stats.refresh(shards), ctx
    finally:
        pass_context.clear()


async def test_the_refresh_copies_an_hours_terms_with_the_corpus_row_and_drops_the_hour(
    world: Any,
) -> None:
    shard, cell = world.shard, world.cell
    shard.place("org-a", 5, 1)
    shard.count(1, 5, 1, {(A, 3): 2, (B, 40): 1})
    result = await content_term_stats.refresh()
    assert result.as_dict() == {"hours": 1, "carried": 0, "rows": 3, "held": 0, "taken_back": 0}
    # One insert: the slice's terms and its corpus row land together.
    assert cell.inserts == 1
    assert cell.written == sorted([(1, CORPUS_TERM), (1, A), (1, B)], key=lambda w: w[1])
    assert cell.counts() == {
        (1, A): (2, 2, [(3, 0, 2)]),
        (1, B): (1, 1, [(40, 0, 1)]),
        (1, CORPUS_TERM): (3, 0, []),
    }
    row = cell.rows[5, A, 1, 1]
    assert (row["org"], row["namespace"], row["shard"]) == ("org-a", "ns1", 1)
    assert shard.dropped == [1]
    # Nothing settled: nothing written.
    again, ctx = await _pass()
    assert again.hours == 0 and ctx.idle and cell.inserts == 1


def test_the_rollup_row_fills_every_column_of_loom_content_term_stats_but_its_stamp() -> None:
    page_row = {
        "org": "org-a",
        "namespace": "ns1",
        "org_id": 5,
        "ns_id": 1,
        "term": A,
        "chunks": 2,
        "postings": 2,
        "crossings": [(3, 0, 2)],
    }
    row = content_term_stats._row(page_row, 1)
    # `refreshed` keeps its DEFAULT: the write time is the slice's stamp.
    assert set(row) == set(column_names("content_term_stats")) - {"refreshed"}


async def test_the_refresh_is_idempotent_and_picks_up_a_delta(world: Any) -> None:
    shard, cell = world.shard, world.cell
    shard.place("org-a", 5, 1)
    shard.count(1, 5, 1, {(A, 3): 2, (B, 40): 1, (C, 7): 1})
    shard.fail_drop = True
    await content_term_stats.refresh()
    first = cell.counts()
    # The hour stayed: the next pass writes the same rows again, then drops it.
    shard.fail_drop = False
    await content_term_stats.refresh()
    assert cell.counts() == first and shard.dropped == [1]
    # A later hour's delta: alpha gains a better posting, gamma's only one ends.
    shard.count(2, 5, 1, {(A, 0): 1})
    shard.count(2, 5, 1, {(C, 7): -1})
    stamp = cell.rows[5, CORPUS_TERM, 1, 1]["refreshed"]
    result = await content_term_stats.refresh()
    assert result.rows == 3
    counts = cell.counts()
    assert counts[1, A] == (3, 3, [(0, 0, 1), (3, 1, 2)])
    # An ended term is written as deleted, which a read leaves out.
    assert (1, C) not in counts and cell.rows[5, C, 1, 1]["is_deleted"] == 1
    assert counts[1, B] == first[1, B]
    assert cell.rows[5, CORPUS_TERM, 1, 1]["refreshed"] > stamp


async def test_the_refresh_pages_through_an_hour_and_moves_the_stamp_with_each_page(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_term_stats, "PAGE", 2)
    shard, cell = world.shard, world.cell
    shard.place("org-a", 5, 1)
    terms = sorted(postings.term_id(f"w{i}") for i in range(5))
    shard.count(1, 5, 1, {(t, 9): 1 for t in terms})
    await content_term_stats.refresh()
    # The corpus row leads the first page and is written again with each later one.
    assert cell.written == [
        (1, CORPUS_TERM),
        (1, terms[0]),
        (1, CORPUS_TERM),
        (1, terms[1]),
        (1, terms[2]),
        (1, CORPUS_TERM),
        (1, terms[3]),
        (1, terms[4]),
    ]
    # The last page, read because the one before it was full, is empty.
    assert shard.pages == 4 and cell.inserts == 3 and shard.dropped == [1]


async def test_a_turn_cut_short_carries_its_rest_and_the_next_pass_goes_on_from_there(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_term_stats, "PAGE", 2)
    shard, cell, clock = world.shard, world.cell, world.clock
    shard.place("org-a", 5, 1)
    terms = sorted(postings.term_id(f"w{i}") for i in range(7))
    shard.count(1, 5, 1, {(t, 9): 1 for t in terms})
    shard.page_s = 10.0
    # A page takes 10 s, so 25 s leave room for one: the rest moves to the next second.
    result, ctx = await _pass(clock, 25.0)
    assert result.as_dict() == {"hours": 0, "carried": 1, "rows": 2, "held": 0, "taken_back": 0}
    assert ctx.behind and not ctx.idle
    assert shard.dropped == [1] and set(shard.changes) == {2}
    assert shard.changes[2] == {(5, 1, t) for t in terms[1:]}
    # The next passes go on from the carried rest, none of it read twice.
    result, ctx = await _pass(clock, 25.0)
    assert result.carried == 1 and cell.written[-1] == (1, terms[2])
    result, _ = await _pass(clock, 1000.0)
    assert result.hours == 1 and not shard.changes
    assert [t for _, t in cell.written if t != CORPUS_TERM] == terms
    assert set(cell.counts()) == {(1, t) for t in [CORPUS_TERM, *terms]}


async def test_each_shard_takes_a_share_of_the_pass_so_none_waits_out_anothers_backlog(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(content_term_stats, "PAGE", 1)
    clock = world.clock
    shards = {1: world.shard, 2: Shard(clock)}
    for s in shards.values():
        s.page_s = 10.0
        s.place("org-a", 5, 1)
    # Shard 1 holds a large hour, shard 2 a small one.
    shards[1].count(1, 5, 1, {(postings.term_id(f"w{i}"), 9): 1 for i in range(20)})
    shards[2].count(1, 5, 1, {(A, 9): 1})

    async def client(shard_id: int) -> Shard:
        return shards[shard_id]

    monkeypatch.setattr(content_directory, "writer_client", client)
    spec = worker_spec("content_term_stats")
    result, ctx = await _pass(clock, 100.0, [1, 2])
    # Shard 1's turn ends with half of the 100 s left less a page's room, after 3 pages;
    # shard 2 copies its hour in 3; shard 1 reads 2 more in what is left.
    assert (shards[1].pages, shards[2].pages) == (5, 3)
    assert shards[2].dropped == [1] and not shards[2].changes
    assert (result.hours, result.carried) == (1, 2) and ctx.behind
    behind = settings.knowledge_content_term_stats_behind_interval_seconds
    assert supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count)) == behind
    # A shard that fails sits out the pass and does not slow the others' backlog: the
    # next pass still comes after the behind interval.
    shards[2].count(2, 5, 1, {(B, 9): 1})
    shards[2].fail_drop = True
    _, ctx = await _pass(clock, 100.0, [1, 2])
    assert [what for what, *_ in ctx.failures] == ["content shard 2"] and ctx.behind
    assert supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count)) == behind


async def test_the_refresh_writes_only_active_namespaces_and_carries_an_orgs_that_takes_no_work(
    world: Any,
) -> None:
    shard, cell = world.shard, world.cell
    shard.place("org-a", 5, 1)
    shard.place("org-a", 5, 2, state="dropping")
    shard.place("", 5, 3)  # an org's deletion cleared its names
    shard.place("org-b", 6, 1)
    for org_id, ns_id in ((5, 1), (5, 2), (5, 3), (6, 1)):
        shard.count(1, org_id, ns_id, {(A, 3): 1})
    world.refused.append("org-b")
    result = await content_term_stats.refresh()
    assert {(r["org_id"], r["ns_id"]) for r in cell.rows.values()} == {(5, 1)}
    # The hour is dropped and org b's changes wait in the current hour: the next passes
    # write nothing of the others again.
    assert result.held == 1 and shard.dropped == [1]
    assert shard.changes == {NOW: {(6, 1, A), (6, 1, CORPUS_TERM)}}
    inserts = cell.inserts
    await content_term_stats.refresh()
    assert cell.inserts == inserts
    # Once the hour they wait in has settled and org b takes work, they are copied.
    world.refused.clear()
    shard.changes[3] = shard.changes.pop(NOW)
    await content_term_stats.refresh()
    assert {(r["org_id"], r["ns_id"]) for r in cell.rows.values()} == {(5, 1), (6, 1)}


async def test_a_slice_whose_namespace_leaves_active_while_it_is_written_is_taken_back(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard, cell = world.shard, world.cell
    named: list[list[str]] = []
    mutate_org = ch.mutate_org

    async def checked(orgs: Any, *args: Any, **kwargs: Any) -> int:
        named.append(list(orgs))
        return await mutate_org(orgs, *args, **kwargs)

    # The delete is a mutation of the org's rows, which a move's check must see.
    monkeypatch.setattr(ch, "mutate_org", checked)
    shard.place("org-a", 5, 1)
    shard.place("org-a", 5, 2)
    shard.count(1, 5, 1, {(A, 3): 1})
    shard.count(1, 5, 2, {(A, 3): 1})

    def erased() -> None:
        # A namespace erasure turns namespace 2's placement `dropping` and deletes its rows
        # after the page read it as active.
        shard.place("org-a", 5, 2, state="dropping")

    shard.after_page = erased
    result = await content_term_stats.refresh()
    assert result.taken_back == 1 and named == [["org-a"]]
    assert {(r["org_id"], r["ns_id"]) for r in cell.rows.values()} == {(5, 1)}


async def test_a_failing_shard_is_noted_and_the_pass_goes_on(world: Any) -> None:
    world.shard.place("org-a", 5, 1)
    world.shard.count(1, 5, 1, {(A, 3): 1})
    world.shard.fail_drop = True
    _, ctx = await _pass()
    assert [what for what, *_ in ctx.failures] == ["content shard 1"]
    assert not ctx.idle


# -- the pod cache ------------------------------------------------------------------------


async def _scope_stats(
    org_id: int, scope: Sequence[tuple[int, int]], terms: list[int]
) -> ScopeStats:
    """The scope's statistics, joining a running read of any age."""
    return await content_bm25.scope_stats(org_id, scope, terms, max_age_s=math.inf)


def _postings(stats: TermStats) -> int:
    """A term's postings over every level: the last crossing's running count."""
    _, before, n = stats.crossings[-1]
    return int(before + n)


async def test_a_scope_reads_the_rollup_once_and_serves_its_entry_for_its_ttl(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard, cell = world.shard, world.cell
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(content_bm25, "time", clock)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(content_bm25.settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    for ns_id in (1, 2):
        shard.place("org-a", 5, ns_id)
    shard.count(1, 5, 1, {(A, 3): 2, (B, 9): 1})
    shard.count(1, 5, 2, {(A, 5): 1})
    await content_term_stats.refresh()
    scope = [(1, 1), (2, 1)]

    first = await _scope_stats(5, scope, [A])
    assert cell.reads == 1
    assert (first.chunks, first.namespaces, postings.chunks_of(first, A)) == (4, (1, 2), 3)
    # Each namespace's counts apart.
    assert {ns: s.chunks for ns, s in first.terms[A].items()} == {1: 2, 2: 1}
    assert await _scope_stats(5, list(reversed(scope)), [A]) == first
    assert cell.reads == 1
    # A term the entry lacks reads the rollup; at the same stamp the entry keeps alpha.
    both = await _scope_stats(5, scope, [A, B])
    assert cell.reads == 2 and postings.chunks_of(both, B) == 1
    clock.advance(30)
    assert postings.chunks_of(await _scope_stats(5, scope, [B]), B) == 1
    assert cell.reads == 2

    # A refresh moves namespace 2's stamp: the entry still serves within its TTL, the most
    # an entry trails the rollup.
    shard.count(2, 5, 2, {(A, 5): 4})
    await content_term_stats.refresh()
    assert postings.chunks_of(await _scope_stats(5, scope, [A]), A) == 3
    assert cell.reads == 2
    # Past it, the read finds another stamp and replaces the entry: beta, read at the old
    # stamp, is read again.
    clock.advance(31)
    assert postings.chunks_of(await _scope_stats(5, scope, [A]), A) == 7
    assert cell.reads == 3
    await _scope_stats(5, scope, [B])
    assert cell.reads == 4
    # A narrower scope is an entry of its own.
    assert postings.chunks_of(await _scope_stats(5, [(1, 1)], [A]), A) == 2
    assert cell.reads == 5


async def test_an_entrys_stamp_holds_every_slice_and_its_weight_counts_them(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard, cell = world.shard, world.cell
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(content_bm25, "time", clock)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(content_bm25.settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    shard.place("org-a", 5, 1)
    shard.count(1, 5, 1, {(A, 3): 2})
    await content_term_stats.refresh()
    # Slice (2, 1) has no row yet: the stamp holds it at 0.
    scope = [(1, 1), (2, 1)]
    await _scope_stats(5, scope, [A])
    entry = content_bm25._SCOPES.get((5, tuple(scope)))
    assert entry is not None
    assert {(ns, ms) for ns, _, ms in entry.stamp if ns == 2} == {(2, 0)}
    # One unit the entry, two a slice, one alpha and one its one level.
    assert content_bm25._weight(entry) == 1 + 2 * 2 + 2
    shard.place("org-a", 5, 2)
    shard.count(2, 5, 2, {(A, 4): 1})
    await content_term_stats.refresh()
    clock.advance(61)
    assert postings.chunks_of(await _scope_stats(5, scope, [A]), A) == 3
    assert cell.reads == 2


async def test_a_slice_that_counts_no_chunk_still_moves_its_stamp(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard, cell = world.shard, world.cell
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(content_bm25, "time", clock)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(content_bm25.settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    shard.place("org-a", 5, 1)
    # Access-listed documents alone: postings, no counted chunk, no corpus row in term_df.
    shard.count(1, 5, 1, {(B, 9): 1}, counted=False)
    await content_term_stats.refresh()
    # The corpus row is written live with no counts, so the slice has a stamp.
    corpus = cell.rows[5, CORPUS_TERM, 1, 1]
    assert (corpus["chunks"], corpus["postings"], corpus["is_deleted"]) == (0, 0, 0)
    scope = [(1, 1)]
    assert _postings((await _scope_stats(5, scope, [B])).terms[B][1]) == 1
    # Beta grows. A read for another word within the TTL finds the stamp moved and
    # replaces the entry, so beta is read again rather than kept from the old stamp.
    shard.count(2, 5, 1, {(B, 9): 100}, counted=False)
    await content_term_stats.refresh()
    clock.advance(50)
    await _scope_stats(5, scope, [C])
    assert _postings((await _scope_stats(5, scope, [B])).terms[B][1]) == 101
    assert cell.reads == 3


async def test_an_entry_stops_growing_at_the_caches_bound_and_one_past_it_alone_is_not_kept(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    shard, cell = world.shard, world.cell
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(content_bm25, "time", clock)
    monkeypatch.setattr(ttl_cache, "time", clock)
    monkeypatch.setattr(settings, "knowledge_bm25_corpus_ttl_s", 60.0)
    shard.place("org-a", 5, 1)
    shard.count(1, 5, 1, {(A, 3): 2, (B, 9): 1})
    await content_term_stats.refresh()
    scope = [(1, 1)]
    key = (5, tuple(scope))

    def kept() -> set[int] | None:
        entry = content_bm25._SCOPES.get(key)
        return None if entry is None else set(entry.terms)

    # One unit the entry, two its slice, two a term of one level: one term fits.
    monkeypatch.setattr(content_bm25, "_UNITS_KEPT", 1 + 2 + 2)
    await _scope_stats(5, scope, [A])
    assert kept() == {A}
    # Beta beside alpha would pass the bound: the entry is beta's alone.
    await _scope_stats(5, scope, [B])
    assert kept() == {B} and cell.reads == 2
    # An entry past the bound alone is not kept, so each search reads the rollup.
    monkeypatch.setattr(content_bm25, "_UNITS_KEPT", 4)
    content_bm25.reset_cache()
    found = await _scope_stats(5, scope, [A])
    assert postings.chunks_of(found, A) == 2 and kept() is None
    await _scope_stats(5, scope, [A])
    assert cell.reads == 4

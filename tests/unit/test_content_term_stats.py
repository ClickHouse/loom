"""The lexical leg's plan from a scope's term statistics
(server/knowledge/domain/content_postings.py, server/knowledge/app/content_bm25.py) and the
refresh that copies content shards' term counts to the cell's rollup
(server/knowledge/app/content_term_stats.py): fake shard and cell clients that answer the
modules' statements from rows, and the shard's page statement on clickhouse-local."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Sequence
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
    ScopeStats,
    TermRead,
    TermStats,
)
from server.knowledge.store import content_postings as postings_store
from server.knowledge.store import content_term_stats as store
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
    """One term's postings over 32 slices of skewed sizes whose chunk lengths differ: the
    largest slices hold the longest chunks, so the lightest postings. Each slice's counts,
    and every posting's term count, chunk length and key."""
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
    """Which postings every shard's read of `read` takes."""
    if read.level is None:
        return np.ones(len(levels), dtype=bool)
    at = levels == read.level
    if read.key is not None:
        at &= keys < np.uint64(read.key)
    return (levels < read.level) | at


@pytest.mark.parametrize("budget", [64, 1024])
@pytest.mark.parametrize("times", [2.5, 16, 300])
@pytest.mark.parametrize("seed", [1, 2])
def test_merged_crossings_read_about_twice_the_budget_and_every_one_of_the_scopes_best(
    budget: int, times: float, seed: int
) -> None:
    stats, (tf, lengths), keys = _skewed_split(int(times * budget), seed)
    levels = np.array([postings.level(int(t), int(dl)) for t, dl in zip(tf, lengths, strict=True)])
    scope = postings.merged(stats)
    assert scope is not None and scope.chunks == len(levels)
    read = postings.term_read(7, scope, 2 * budget)
    assert read.level is not None
    taken = _taken(read, levels, keys)
    assert 1.5 * budget <= taken.sum() <= 2.5 * budget
    # The scope's best by BM25 at its own average length, which levels only approximate:
    # every one is read.
    avgdl = float(lengths.mean())
    scores = [
        bm25.term(float(t), 1.0, dl=float(dl), avgdl=avgdl)
        for t, dl in zip(tf, lengths, strict=True)
    ]
    best = np.argsort(-np.array(scores), kind="stable")[:budget]
    assert taken[best].all()


def test_a_term_within_the_target_is_read_whole_and_tau_ends_a_level_or_cuts_its_keys() -> None:
    stats, _, _ = _skewed_split(100, 3)
    scope = postings.merged(stats)
    assert scope is not None
    assert postings.term_read(7, scope, 100) == TermRead(7, None, None)
    # The target ends where τ ends: the whole level, no key.
    stats_ = TermStats(3, ((0, 0, 4), (5, 4, 2), (9, 6, 10)))
    assert postings.term_read(7, stats_, 6) == TermRead(7, 5, None)
    # Half of τ's postings: half the keys.
    assert postings.term_read(7, stats_, 5) == TermRead(7, 5, 1 << 63)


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
    assert postings.merged([]) is None
    # A slice whose postings all ended, or whose count is a delta not yet corrected, adds
    # no chunk and no level.
    assert postings.merged([one, TermStats(-2, ())]) == one
    assert postings.merged([TermStats(0, ()), TermStats(-1, ())]) == TermStats(0, ())
    two = postings.merged([one, one])
    assert two is not None and two.chunks == 8
    assert postings.through(two.crossings, 3) == pytest.approx(4)
    assert postings.through(two.crossings, 9) == pytest.approx(14)
    assert postings.through(two.crossings, LEVELS - 1) == pytest.approx(14)


def test_a_term_above_the_cap_draws_no_candidates_and_still_counts_in_the_idfs() -> None:
    common, rare = postings.term_id("common"), postings.term_id("rare")
    scope = ScopeStats(
        1000,
        200_000,
        {
            common: TermStats(101, ((0, 0, 50_000),)),
            rare: TermStats(100, ((0, 0, 50_000),)),
        },
    )
    plan = postings.plan(
        scope,
        [common, rare, rare],
        1.0,
        budget=100,
        margin=2.0,
        cap=0.1,
        widen_below=0.3,
        widen_max=8.0,
    )
    assert [r.term for r in plan.reads] == [rare]
    assert set(plan.summed.idfs) == {common, rare}
    assert plan.summed.n == 1000 and plan.summed.avgdl == 200.0
    (read,) = plan.reads
    assert read.level == 0 and read.key == int(200 / 50_000 * _KEYS)


def test_a_term_the_statistics_hold_no_postings_of_reads_its_best_to_the_target_on_each_shard() -> (
    None
):
    held, new, ended = (postings.term_id(w) for w in ("held", "new", "ended"))
    scope = ScopeStats(1000, 200_000, {held: TermStats(5, ((0, 0, 5),)), ended: TermStats(0, ())})
    plan = postings.plan(
        scope,
        [held, new, ended],
        0.5,
        budget=100,
        margin=2.0,
        cap=0.1,
        widen_below=0.3,
        widen_max=8.0,
    )
    assert plan.reads == (
        TermRead(held, None, None),
        TermRead(new, None, None, 200),
        TermRead(ended, None, None, 200),
    )
    # Not counted yet: the IDF of a term no chunk holds.
    assert plan.summed.idfs[new] == bm25.idf(0, 1000)
    # An empty scope: every term so, at no cap.
    plan = postings.plan(
        ScopeStats(0, 0, {}),
        [new],
        None,
        budget=100,
        margin=2.0,
        cap=0.1,
        widen_below=0.3,
        widen_max=8.0,
    )
    assert plan.reads == (TermRead(new, None, None, 1600),)


def test_a_narrow_reader_widens_its_read_up_to_the_most() -> None:
    def widen(share: float | None) -> float:
        return postings.widening(share, below=0.3, most=8.0)

    assert [widen(s) for s in (1.0, 0.3, 0.1, 0.0375, 0.03, 0.0, None)] == pytest.approx(
        [1.0, 1.0, 3.0, 8.0, 8.0, 8.0, 8.0]
    )
    t = postings.term_id("alpha")
    scope = ScopeStats(100, 1000, {t: TermStats(5, ((0, 0, 1 << 40),))})

    def key(share: float) -> int:
        (r,) = postings.plan(
            scope, [t], share, budget=1000, margin=2.0, cap=1.0, widen_below=0.3, widen_max=8.0
        ).reads
        assert r.key is not None
        return r.key

    assert key(0.5) == key(1.0)
    assert key(0.1) / key(1.0) == pytest.approx(3.0, rel=1e-6)
    assert key(0.01) / key(1.0) == pytest.approx(8.0, rel=1e-6)


def test_the_leg_reads_each_term_to_a_level_a_key_or_a_limit_and_only_readable_groups() -> None:
    reads = [
        TermRead(7, 3, 1 << 63),
        TermRead(8, 1015, None),
        TermRead(9, None, None),
        TermRead(11, None, None, 400),
    ]
    readable = postings_store.readable_groups({1: [0, 4], 2: [1]})
    sql, params = postings_store.leg_sql(
        5, [1, 2], reads, {7: 1.5, 8: 0.5, 9: 2.0, 10: 0.1, 11: 3.0}, 200.0, readable, 200
    )
    assert "ns_id IN {ns_ids:Array(UInt64)}" in sql
    assert (
        "(term = {t0:UInt64} AND (level < {l0:UInt16} OR (level = {l0:UInt16} "
        "AND doc_key8 < {k0:UInt64})))"
    ) in sql
    assert "(term = {t1:UInt64} AND level <= {l1:UInt16})" in sql
    assert "(term = {t2:UInt64})" in sql
    # A limited read is a branch of its own, the term's best postings on the shard.
    assert "term = {t3:UInt64} ORDER BY level, doc_key8 LIMIT {n3:UInt32}" in sql
    assert sql.count(" UNION ALL ") == 1 and sql.count(readable[0]) == 2
    assert (params["l0"], params["k0"], params["l1"], params["n3"]) == (3, 1 << 63, 1015, 400)
    assert "k1" not in params and "l2" not in params and "l3" not in params
    assert params["ns_ids"] == [1, 2] and params["terms"] == [7, 8, 9, 10, 11]
    assert (params["rn0"], params["rg0"], params["rn1"], params["rg1"]) == (1, [0, 4], 2, [1])
    assert "(0)" in postings_store.leg_sql(5, [1], [], {}, 0.0, readable, 10)[0]


def test_the_plan_reads_its_settings_when_it_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    t = postings.term_id("alpha")
    scope = ScopeStats(100, 1000, {t: TermStats(5, ((0, 0, 1 << 40),))})
    s = content_bm25.settings
    monkeypatch.setattr(s, "knowledge_content_lexical_postings_per_term", 1000)
    monkeypatch.setattr(s, "knowledge_content_lexical_read_margin", 2.0)
    monkeypatch.setattr(s, "knowledge_content_lexical_df_share_cap", 0.1)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.3)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 8.0)

    def key(share: float) -> int:
        (r,) = content_bm25.lexical_plan(scope, [t], share).reads
        assert r.key is not None
        return r.key

    full = key(1.0)
    assert full == int(2000 / (1 << 40) * _KEYS)
    assert key(0.1) / full == pytest.approx(3.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_max", 2.0)
    assert key(0.1) / full == pytest.approx(2.0, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_widen_below_share", 0.15)
    assert key(0.1) / full == pytest.approx(1.5, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_read_margin", 1.0)
    assert key(1.0) / full == pytest.approx(0.5, rel=1e-6)
    monkeypatch.setattr(s, "knowledge_content_lexical_df_share_cap", 0.01)
    assert content_bm25.lexical_plan(scope, [t], 1.0).reads == ()
    monkeypatch.setattr(s, "knowledge_content_lexical_candidates", 50)
    plan = content_bm25.lexical_plan(scope, [t], 1.0)
    _, params = content_bm25.leg_statement(9, [1], plan, postings_store.readable_groups({1: [0]}))
    assert params["keep"] == 50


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

    async def registry() -> Any:
        return SimpleNamespace(shards={1: None})

    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(content_directory, "registry", registry)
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


def test_the_refresh_runs_on_its_interval_within_its_own_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_term_stats_interval_seconds", 600)
    monkeypatch.setattr(settings, "knowledge_content_term_stats_behind_interval_seconds", 120)
    monkeypatch.setattr(settings, "knowledge_content_term_stats_pass_seconds", 900)
    spec = worker_spec("content_term_stats")
    assert spec.interval_seconds == 600 and spec.behind_interval_seconds == 120
    # A pass may run past the interval: its bound is its own setting.
    assert spec.deadline_seconds() == 900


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

    first = await content_bm25.scope_stats(5, scope, [A])
    assert cell.reads == 1
    assert (first.chunks, first.terms[A].chunks) == (4, 3)
    assert await content_bm25.scope_stats(5, list(reversed(scope)), [A]) == first
    assert cell.reads == 1
    # A term the entry lacks reads the rollup; at the same stamp the entry keeps alpha.
    both = await content_bm25.scope_stats(5, scope, [A, B])
    assert cell.reads == 2 and both.terms[B].chunks == 1
    clock.advance(30)
    assert (await content_bm25.scope_stats(5, scope, [B])).terms[B].chunks == 1
    assert cell.reads == 2

    # A refresh moves namespace 2's stamp: the entry still serves within its TTL, the most
    # an entry trails the rollup.
    shard.count(2, 5, 2, {(A, 5): 4})
    await content_term_stats.refresh()
    assert (await content_bm25.scope_stats(5, scope, [A])).terms[A].chunks == 3
    assert cell.reads == 2
    # Past it, the read finds another stamp and replaces the entry: beta, read at the old
    # stamp, is read again.
    clock.advance(31)
    assert (await content_bm25.scope_stats(5, scope, [A])).terms[A].chunks == 7
    assert cell.reads == 3
    await content_bm25.scope_stats(5, scope, [B])
    assert cell.reads == 4
    # A narrower scope is an entry of its own.
    assert (await content_bm25.scope_stats(5, [(1, 1)], [A])).terms[A].chunks == 2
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
    await content_bm25.scope_stats(5, scope, [A])
    entry = content_bm25._SCOPES.get((5, tuple(scope)))
    assert entry is not None
    assert {(ns, ms) for ns, _, ms in entry.stamp if ns == 2} == {(2, 0)}
    # One unit the entry, two a slice, one alpha and one its one level.
    assert content_bm25._weight(entry) == 1 + 2 * 2 + 2
    shard.place("org-a", 5, 2)
    shard.count(2, 5, 2, {(A, 4): 1})
    await content_term_stats.refresh()
    clock.advance(61)
    assert (await content_bm25.scope_stats(5, scope, [A])).terms[A].chunks == 3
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
    assert _postings((await content_bm25.scope_stats(5, scope, [B])).terms[B]) == 1
    # Beta grows. A read for another word within the TTL finds the stamp moved and
    # replaces the entry, so beta is read again rather than kept from the old stamp.
    shard.count(2, 5, 1, {(B, 9): 100}, counted=False)
    await content_term_stats.refresh()
    clock.advance(50)
    await content_bm25.scope_stats(5, scope, [C])
    assert _postings((await content_bm25.scope_stats(5, scope, [B])).terms[B]) == 101
    assert cell.reads == 3

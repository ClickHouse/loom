"""`content_recount.recount_now`, the recount of one namespace's `term_df` that a restore, a
split and a cutover run (docs/architecture/content-shards.md#restore), with no ClickHouse:
the store's reads and inserts faked over a namespace's live postings and a `term_df` that
takes each inserted delta once a token. Its term ranges run up to
`knowledge_content_recount_now_concurrency` at a time, within a bounded pool, or within a
bound shared with other namespaces' recounts, and write the rows, under the tokens, that one
range after another writes; a failed range or a stopped pass fails the recount with its own
error and starts nothing after it, and a retry of the same run adds nothing."""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any, NamedTuple, cast

import pytest

from server.knowledge.app import content_recount
from server.knowledge.domain.content_postings import LAST_TERM, TermCount, recount_steps
from server.knowledge.store import content_postings as store
from server.settings import settings
from server.workers import pass_context

ORG, NS = 7, 11
Counts = dict[tuple[int, int], tuple[int, int]]


class Posting(NamedTuple):
    """One chunk's postings of a term at a level, under the chunk's document key."""

    term: int
    level: int
    key: int
    postings: int


def _step(token: str) -> int:
    """The first term of the step a correction token names."""
    return int(token.rsplit(":", 2)[1])


def _counts(live: Sequence[Posting]) -> Counts:
    out: Counts = {}
    for p in live:
        chunks, n = out.get((p.term, p.level), (0, 0))
        out[p.term, p.level] = (chunks + 1, n + p.postings)
    return out


class Shard:
    """A namespace's live postings and `term_df` on a fake shard, passed as the shard
    client. A read can be held on an event (`holds`, by the first term of its step) or fail
    (`failing`); an insert can be held before it lands or after (`unlanded`, `unacked`). Each
    read yields to the loop a number of times `seed` draws, so the steps' reads and inserts
    interleave."""

    def __init__(
        self, live: Sequence[Posting], term_df: Counts, plan: store.Plan, seed: int = 0
    ) -> None:
        self.live = list(live)
        self.term_df = dict(term_df)
        self.found = plan
        self.rng = random.Random(seed)
        self.holds: dict[int, asyncio.Event] = {}
        self.failing: set[int] = set()
        self.unlanded: dict[int, asyncio.Event] = {}
        self.unacked: dict[int, asyncio.Event] = {}
        self.landed: set[str] = set()
        # Every insert sent, as (token, rows), and what the reads and inserts did, in order.
        self.inserts: list[tuple[str, tuple[TermCount, ...]]] = []
        self.log: list[tuple[str, int]] = []
        self.running = 0
        self.most = 0

    def exact(self) -> bool:
        return {k: v for k, v in self.term_df.items() if v != (0, 0)} == _counts(self.live)

    @asynccontextmanager
    async def statement(self, step: int | None) -> AsyncIterator[None]:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            if step is not None:
                self.log.append(("read", step))
                if step in self.holds:
                    await self.holds[step].wait()
                if step in self.failing:
                    self.log.append(("failed", step))
                    raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
            for _ in range(self.rng.randint(1, 4)):
                await asyncio.sleep(0)
            yield
        finally:
            self.running -= 1

    async def plan(self, org_id: int, ns_id: int, span: int) -> store.Plan:
        return self.found

    async def recount(
        self, org_id: int, ns_id: int, lo: int, hi: int, heavy: Sequence[int]
    ) -> list[TermCount]:
        async with self.statement(lo):
            want = _counts([p for p in self.live if lo <= p.term <= hi and p.term not in heavy])
            have = {k: v for k, v in self.term_df.items() if lo <= k[0] <= hi and k[0] not in heavy}
            out = []
            for key in sorted(want.keys() | have.keys()):
                w, h = want.get(key, (0, 0)), have.get(key, (0, 0))
                if w != h:
                    out.append(TermCount(org_id, ns_id, *key, w[0] - h[0], w[1] - h[1]))
            return out

    async def term_slice(
        self, org_id: int, ns_id: int, term: int, first: int, last: int
    ) -> store.Counts:
        async with self.statement(None):
            found = _counts([p for p in self.live if p.term == term and first <= p.key <= last])
            return {level: counts for (_, level), counts in found.items()}

    async def heavy_term_df(self, org_id: int, ns_id: int, term: int) -> store.Counts:
        async with self.statement(None):
            return {level: v for (t, level), v in self.term_df.items() if t == term}

    async def insert_term_counts(self, rows: Sequence[TermCount], token: str) -> None:
        step = _step(token)
        self.inserts.append((token, tuple(rows)))
        self.log.append(("insert", step))
        if step in self.unlanded:
            await self.unlanded[step].wait()
        if token not in self.landed:
            self.landed.add(token)
            for r in rows:
                chunks, n = self.term_df.get((r.term, r.level), (0, 0))
                self.term_df[r.term, r.level] = (chunks + r.chunks, n + r.postings)
        if step in self.unacked:
            await self.unacked[step].wait()


@pytest.fixture(autouse=True)
def fake_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store's statements go to the `Shard` passed as the client."""
    for name in ("plan", "recount", "term_slice", "heavy_term_df", "insert_term_counts"):
        monkeypatch.setattr(store, name, getattr(Shard, name))


async def _recount(shard: Shard) -> int:
    return await content_recount.recount_now(cast(Any, shard), ORG, NS, "r1")


async def _settle() -> None:
    """Let every task that can run do so until it waits on something the test holds."""
    for _ in range(200):
        await asyncio.sleep(0)


def _ranges(monkeypatch: pytest.MonkeyPatch, concurrency: int, span: int = 100) -> None:
    monkeypatch.setattr(settings, "knowledge_content_recount_range_postings", span)
    monkeypatch.setattr(settings, "knowledge_content_recount_now_concurrency", concurrency)


def _ten_steps() -> tuple[list[int], list[Posting], Counts, store.Plan]:
    """A namespace of 10 ranges of 100 postings, each with a term whose `term_df` counts a
    chunk twice: the first term of each range, its posting and its counts."""
    plan = store.Plan(1000, {})
    firsts = [step.lo for step in recount_steps(plan.postings, plan.heavy, 100, 0, LAST_TERM)]
    live = [Posting(lo + 1, 0, lo, 2) for lo in firsts]
    term_df = {(lo + 1, 0): (2, 4) for lo in firsts}
    return firsts, live, term_df, plan


@pytest.mark.parametrize(("concurrency", "pool", "at_once"), [(3, 64, 3), (8, 3, 3), (5, 0, 5)])
async def test_the_ranges_run_up_to_the_setting_at_a_time_within_the_pool(
    monkeypatch: pytest.MonkeyPatch, concurrency: int, pool: int, at_once: int
) -> None:
    """At most the setting's ranges at once, and no more than a bounded pool holds, past
    which a statement is refused; a pool of 0 is unbounded."""
    _ranges(monkeypatch, concurrency)
    monkeypatch.setattr(settings, "ch_pool_maxsize", pool)
    firsts, live, term_df, plan = _ten_steps()
    assert len(firsts) == 10
    shard = Shard(live, term_df, plan)
    release = asyncio.Event()
    shard.holds = dict.fromkeys(firsts, release)
    run = asyncio.create_task(_recount(shard))
    await _settle()
    assert shard.running == at_once and shard.log == [("read", lo) for lo in firsts[:at_once]]
    release.set()
    assert await run == 10
    assert shard.most == at_once
    assert sorted(lo for what, lo in shard.log if what == "read") == firsts
    assert shard.exact()


def _namespace(seed: int) -> tuple[list[Posting], Counts, store.Plan]:
    """A seeded namespace of 12 ranges of 50 postings and two heavy terms of 3 slices each,
    and a `term_df` off by seeded deltas: on light and heavy terms, and on terms no live
    posting holds."""
    rng = random.Random(seed)
    heavy = [rng.randrange(1, LAST_TERM) for _ in range(2)]
    live = [
        Posting(term, rng.randrange(3), rng.randrange(1 << 64), rng.randint(1, 3))
        for term in [rng.randrange(1, LAST_TERM) for _ in range(150)]
        for _ in range(rng.randint(1, 4))
    ]
    live += [
        Posting(term, rng.randrange(3), rng.randrange(1 << 64), rng.randint(1, 3))
        for term in heavy
        for _ in range(140)
    ]
    term_df = _counts(live)
    off = rng.sample(sorted(term_df), 40) + [(term, 0) for term in heavy]
    for key in off:
        chunks, n = term_df.get(key, (0, 0))
        term_df[key] = (chunks + rng.choice((-1, 1, 2)), n + rng.choice((-2, 1, 3)))
    for _ in range(5):
        term_df[rng.randrange(1, LAST_TERM), 0] = (1, 2)
    return live, term_df, store.Plan(12 * 50 + 2 * 150, dict.fromkeys(heavy, 150))


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_the_corrections_are_those_of_one_range_after_another(
    monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    live, term_df, plan = _namespace(seed)
    steps = recount_steps(plan.postings, plan.heavy, 50, 0, LAST_TERM)
    assert len(steps) == 12
    assert sorted(n for s in steps for _, n in s.heavy) == [3, 3]
    runs: dict[int, tuple[int, Shard]] = {}
    for concurrency in (1, 8):
        _ranges(monkeypatch, concurrency, span=50)
        shard = Shard(live, term_df, plan, seed=seed)
        runs[concurrency] = (await _recount(shard), shard)
    (one_written, one), (eight_written, eight) = runs[1], runs[8]
    assert one.most == 1 and eight.most > 1
    assert len(eight.inserts) == len(set(eight.inserts))
    assert set(eight.inserts) == set(one.inserts) and one.inserts
    assert eight_written == one_written == sum(len(rows) for _, rows in one.inserts)
    assert one.exact() and eight.exact()


async def test_recounts_that_share_a_bound_read_no_more_ranges_at_once_than_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two namespaces' recounts given one bound of 3, as a restore's namespaces share one,
    read 3 ranges at once between them, and one's failure leaves the other's going."""
    _ranges(monkeypatch, 8)
    firsts, live, term_df, plan = _ten_steps()
    failing, going = Shard(live, term_df, plan), Shard(live, term_df, plan)
    release = asyncio.Event()
    for shard in (failing, going):
        shard.holds = dict.fromkeys(firsts, release)
    failing.failing.add(firsts[0])
    slots = asyncio.Semaphore(3)
    runs = [
        asyncio.create_task(content_recount.recount_now(cast(Any, shard), ORG, NS, "r1", slots))
        for shard in (failing, going)
    ]
    await _settle()
    assert failing.running + going.running == 3
    release.set()
    with pytest.raises(RuntimeError, match="MEMORY_LIMIT_EXCEEDED"):
        await runs[0]
    assert await runs[1] == 10 and going.exact()
    assert going.most <= 3


async def _fail_midway(shard: Shard, firsts: list[int]) -> None:
    """At 5 ranges at a time, the 2nd range's insert lands and waits for its answer, the
    3rd's waits before it lands, and the 4th range's read fails while the 1st's and 5th's
    reads run: the recount raises that error."""
    reads = {lo: asyncio.Event() for lo in firsts[:5]}
    shard.holds = dict(reads)
    shard.unacked[firsts[1]] = asyncio.Event()
    shard.unlanded[firsts[2]] = asyncio.Event()
    shard.failing.add(firsts[3])
    run = asyncio.create_task(_recount(shard))
    await _settle()
    assert shard.log == [("read", lo) for lo in firsts[:5]]
    for lo in firsts[1:4]:
        reads[lo].set()
        await _settle()
    with pytest.raises(RuntimeError, match="MEMORY_LIMIT_EXCEEDED"):
        await run
    shard.holds, shard.unacked, shard.unlanded, shard.failing = {}, {}, {}, set()


async def test_a_failed_range_fails_the_recount_and_starts_nothing_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ranges(monkeypatch, 5)
    firsts, live, term_df, plan = _ten_steps()
    shard = Shard(live, term_df, plan)
    await _fail_midway(shard, firsts)
    assert shard.log == [("read", lo) for lo in firsts[:5]] + [
        ("insert", firsts[1]),
        ("insert", firsts[2]),
        ("failed", firsts[3]),
    ]
    # The 2nd range's insert landed, the 3rd's did not.
    assert [token for token, _ in shard.inserts if token in shard.landed] == [shard.inserts[0][0]]


async def test_a_retry_of_the_run_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _ranges(monkeypatch, 5)
    firsts, live, term_df, plan = _ten_steps()
    shard = Shard(live, term_df, plan)
    await _fail_midway(shard, firsts)
    before = dict(shard.inserts)
    assert await _recount(shard) == 9
    again = dict(shard.inserts[len(before) :])
    # The range whose insert landed writes nothing; the one whose insert did not land sends
    # its rows again under the same token.
    assert firsts[1] not in {_step(token) for token in again}
    assert before.keys() & again.keys() == {shard.inserts[1][0]}
    assert all(again[token] == before[token] for token in before.keys() & again.keys())
    _ranges(monkeypatch, 1)
    once = Shard(live, term_df, plan)
    await _recount(once)
    assert shard.term_df == once.term_df and shard.exact()


async def test_a_failure_as_another_range_is_answered_starts_nothing_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 2 at a time, the 2nd range's read fails in the same turn of the loop as the 1st
    range's insert is answered: the 3rd range does not start."""
    _ranges(monkeypatch, 2)
    firsts, live, term_df, plan = _ten_steps()
    shard = Shard(live, term_df, plan)
    answered, failed = asyncio.Event(), asyncio.Event()
    shard.unacked[firsts[0]] = answered
    shard.holds[firsts[1]] = failed
    shard.failing.add(firsts[1])
    run = asyncio.create_task(_recount(shard))
    await _settle()
    assert shard.log == [("read", firsts[0]), ("read", firsts[1]), ("insert", firsts[0])]
    failed.set()
    answered.set()
    with pytest.raises(RuntimeError, match="MEMORY_LIMIT_EXCEEDED"):
        await run
    assert ("read", firsts[2]) not in shard.log


async def test_a_stopped_pass_stops_the_recount_as_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """At 2 at a time, a stop as the 2nd range reads its heavy term escapes as `PassStopped`
    itself, not wrapped in an exception group, and no range starts after it."""
    live, term_df, plan = _namespace(3)
    steps = recount_steps(plan.postings, plan.heavy, 50, 0, LAST_TERM)
    assert steps[1].heavy
    _ranges(monkeypatch, 2, span=50)
    shard = Shard(live, term_df, plan)

    def stopped() -> None:
        shard.log.append(("stopped", 0))
        raise pass_context.PassStopped

    monkeypatch.setattr(pass_context, "check_stop", stopped)
    with pytest.raises(pass_context.PassStopped):
        await _recount(shard)
    stop = shard.log.index(("stopped", 0))
    assert [what for what, _ in shard.log[stop:] if what == "read"] == []
    assert len([what for what, _ in shard.log if what == "read"]) < len(steps)

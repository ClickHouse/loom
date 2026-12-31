"""The read-back worker (`server.code.workers.pr_decisions`): which queued PRs a pass reads,
which wait and why, which it skips for good, and what each mark carries.

The queue is an in-memory stand-in for `pr_decision_reads` (`due` answers the queued rows
never tried, oldest merge first, unless a test names its answer), the extractor a scripted
`extract_pr`, and the trunk `acme/shop` on GitHub with read-back on, under a lease that
stays held. Model calls, the cost cap and the cost events are stubs.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients.github import GitHubError
from server.code.app import pr_decisions_state
from server.code.app.index import erasing
from server.code.app.run_links import repo_id_of_entry
from server.code.domain.index import repos
from server.code.domain.pr_decisions import RETRY_BASE_S, RETRY_MAX_S, PrDecisionsState
from server.code.domain.pr_lexemes import strip_for_read_back
from server.code.store.index import pr_decision_reads as store
from server.code.store.index.pr_decision_reads import Head, ReadRow
from server.code.workers import pr_decisions as worker
from server.core import leases, org_registry
from server.core.ch import sequential_reads_active
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_text
from server.knowledge.app import suppression
from server.knowledge.domain.discussion import speaker_key
from server.llm import customer
from server.memory.app.decision_extract import Dropped, ExtractReport, RecordReport
from server.memory.domain.lineage import is_pr_address, pr_citation
from server.observability import cost_accumulator
from server.settings import settings
from server.workers import pass_context
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

ORG = "acme"
TRUNK = "code-shop"
WORDS = "Writes retry with exponential backoff because a fixed delay overloaded the store. "
BODY = "Retry with backoff\n\n" + WORDS * 6


def _entry(ns: str = TRUNK) -> Any:
    return repo_config(
        org=ORG,
        namespace=ns,
        repo=f"acme/{ns.removeprefix('code-')}",
        git_remote=f"https://github.com/acme/{ns.removeprefix('code-')}.git",
        git_branch="main",
    )


class Queue:
    """The queue's rows by (PR, body sha, requeue), every mark in order, the reads, and
    whether each read ran with sequential consistency."""

    def __init__(self) -> None:
        self.rows: dict[tuple[int, str, int], ReadRow] = {}
        self.marks: list[tuple[int, dict[str, Any]]] = []
        self.today = 0
        self.due_answer: list[ReadRow] | None = None
        self.due_calls: list[dict[str, Any]] = []
        self.sequential: dict[str, bool] = {}

    def add(self, n: int, body: str = BODY, *, days_ago: float = 0.0, **kw: Any) -> ReadRow:
        at = naive_utc_now() - timedelta(days=days_ago)
        row = ReadRow(
            org=ORG,
            namespace=TRUNK,
            pr_number=n,
            body_sha256=sha256_text(body),
            repo_id=kw.pop("repo_id", repo_id_of_entry(_entry())),
            title="Retry with backoff",
            body=body,
            block_claims=("Retry with backoff.",),
            files=("src/store/retry.py",),
            merged_at=at - timedelta(hours=1, seconds=-n),
            author_association="MEMBER",
            forge="github",
            queued_at=at,
            **kw,
        )
        self.rows[_key(row)] = row
        return row

    def row(self, n: int) -> ReadRow:
        (got,) = [r for r in self.rows.values() if r.pr_number == n]
        return got

    async def due(self, ch: Any, org: str, ns: str, *, now_ns: int, limit: int) -> list[ReadRow]:
        self.due_calls.append({"now_ns": now_ns, "limit": limit})
        self.sequential["due"] = sequential_reads_active()
        if self.due_answer is not None:
            return list(self.due_answer)
        rows = [r for r in self.rows.values() if r.state == "queued" and r.attempts == 0]
        return sorted(rows, key=lambda r: (r.merged_at, r.pr_number, r.queued_at))[:limit]

    async def heads(self, ch: Any, org: str, ns: str, prs: list[int]) -> dict[int, list[Head]]:
        self.sequential["heads"] = sequential_reads_active()
        out: dict[int, list[Head]] = {}
        for r in self.rows.values():
            if r.pr_number in prs:
                head = Head(
                    r.body_sha256,
                    r.requeue,
                    r.queued_at,
                    r.attempts,
                    r.repo_id,
                    r.state == "skipped" and r.reason == "replaced",
                )
                out.setdefault(r.pr_number, []).append(head)
        return out

    async def read_today(self, ch: Any, org: str, ns: str, *, since: datetime) -> int:
        self.sequential["read_today"] = sequential_reads_active()
        return self.today

    async def mark(self, ch: Any, row: ReadRow, **changes: Any) -> ReadRow:
        marked = replace(row, **changes, version=row.version + 1)
        self.rows[_key(marked)] = marked
        self.marks.append((row.pr_number, changes))
        return marked

    def marks_of(self, n: int) -> list[dict[str, Any]]:
        return [c for pr, c in self.marks if pr == n]


def _key(r: ReadRow) -> tuple[int, str, int]:
    return (r.pr_number, r.body_sha256, r.requeue)


def _report(*actions: str, **over: Any) -> ExtractReport:
    records = [RecordReport(f"decision:{i:016x}", a, {}) for i, a in enumerate(actions)]  # type: ignore[arg-type]
    return ExtractReport("pr:github.com/acme/shop#1", False, records=records, **over)


class World:
    def __init__(self) -> None:
        self.queue = Queue()
        self.switch = PrDecisionsState(read_back=True, read_back_since=datetime(2026, 1, 1))
        self.model = True
        self.over_cap = False
        self.cap_calls: list[dict[str, Any]] = []
        self.flushed = 0
        self.order: list[str] = []
        self.read: list[int] = []
        self.events: list[dict[str, Any]] = []
        self.answer: Callable[[int], ExtractReport] = lambda n: _report("written")
        self.entries = [_entry()]
        self.held = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    q = w.queue
    for name in ("due", "heads", "read_today", "mark"):
        monkeypatch.setattr(store, name, getattr(q, name))

    async def no_refresh(**kw: Any) -> None:
        return None

    async def refused() -> frozenset[str]:
        return frozenset()

    async def states(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], PrDecisionsState]:
        return {p: w.switch for p in pairs}

    async def not_erased(org: str, ns: str) -> bool:
        return False

    @contextlib.asynccontextmanager
    async def lease(name: str, *, ttl_s: float, **kw: Any) -> AsyncIterator[Any]:
        yield SimpleNamespace(held=w.held)

    async def extract(org: str, trunk: str, pr: Any, **kw: Any) -> ExtractReport:
        w.order.append(f"extract {pr.number}")
        w.read.append(pr.number)
        cost_accumulator.current().cost_usd += 0.002  # type: ignore[union-attr]
        return w.answer(pr.number)

    async def finish(writes: Any) -> None:
        w.order.append("finish")

    def emit(**kw: Any) -> None:
        w.events.append({**kw, "cost_usd": cost_accumulator.current().cost_usd})  # type: ignore[union-attr]

    async def over_cap(org: str, ns: str, **kw: Any) -> bool:
        w.cap_calls.append({"flushed_before": w.flushed, **kw})
        return w.over_cap

    class Emitter:
        async def flush_now(self) -> None:
            w.flushed += 1

    monkeypatch.setattr(worker, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(worker, "configured_repos", lambda: w.entries)
    monkeypatch.setattr(repos, "configured_repos", lambda: w.entries)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(pr_decisions_state, "read_states", states)
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: w.model)
    monkeypatch.setattr(erasing, "being_erased", not_erased)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(worker, "extract_pr", extract)
    monkeypatch.setattr(worker, "finish_writes", finish)
    monkeypatch.setattr(worker, "emit_worker_cost_event_for", emit)
    monkeypatch.setattr(worker, "namespace_over_cap", over_cap)
    monkeypatch.setattr(worker, "get_emitter", Emitter)
    monkeypatch.setattr(worker, "get_client", lambda: None)
    return w


def _blank(c: dict[str, Any]) -> bool:
    return (c.get("title"), c.get("body"), c.get("block_claims")) == ("", "", ())


async def test_switch_off_counts_then_ages_out(world: World) -> None:
    """Fails when a PR queued while read-back was on is read after it was turned off, a
    row is skipped before 7 days, or an aged-out row keeps the PR's text."""
    world.switch = PrDecisionsState(read_back=False)
    world.queue.add(1, days_ago=1)
    world.queue.add(2, days_ago=8)
    result = await worker.run_pass()
    assert world.read == []
    assert result.prs_skipped_switch_off == 2
    assert world.queue.marks_of(1) == [{"reason": "switch_off"}]
    (aged,) = world.queue.marks_of(2)
    assert (aged["state"], aged["reason"]) == ("skipped", "switch_off") and _blank(aged)
    # the reason is written once, not at every pass
    await worker.run_pass()
    assert world.queue.marks_of(1) == [{"reason": "switch_off"}]


async def test_a_read_in_another_repository_does_not_admit_a_short_description(
    world: World,
) -> None:
    world.queue.add(1, days_ago=1, attempts=1, state="read", repo_id="old-repo")
    world.queue.add(1, body="Retry with backoff")
    result = await worker.run_pass()
    assert result.prs_skipped_too_short == 1 and not world.read


async def test_too_short_calls_no_model(world: World) -> None:
    """Fails when a description that held only a Loom block or nothing past its title is
    read by the model."""
    world.queue.add(1, body="Retry with backoff")
    result = await worker.run_pass()
    assert world.read == [] and result.prs_skipped_too_short == 1
    (mark,) = world.queue.marks_of(1)
    assert (mark["state"], mark["reason"]) == ("skipped", "too_short") and _blank(mark)


@pytest.mark.parametrize("earlier", ["read", "retried"])
async def test_a_short_edit_of_a_pr_read_before_is_read(world: World, earlier: str) -> None:
    """Fails when a description cut below the minimum after read-back read (or tried to
    read) an earlier text is skipped `too_short`: the decisions that text stated would
    stay on the trunk with nothing that states them."""
    a = world.queue.add(7, days_ago=0.1)
    world.queue.rows[_key(a)] = (
        replace(a, state="read", attempts=1, title="", body="", block_claims=())
        if earlier == "read"
        else replace(a, state="skipped", reason="replaced", attempts=1)
    )
    world.queue.add(7, body="Retry with backoff")
    result = await worker.run_pass()
    assert world.read == [7] and result.prs_skipped_too_short == 0 and result.prs_read == 1
    assert world.queue.rows[(7, sha256_text("Retry with backoff"), 0)].state == "read"


async def test_daily_cap_leaves_the_rest_queued(world: World) -> None:
    world.queue.today = settings.code_pr_decisions_max_per_day - 1
    for n in (1, 2, 3):
        world.queue.add(n)
    result = await worker.run_pass()
    assert world.read == [1]
    assert (result.prs_read, result.prs_skipped_daily_cap) == (1, 2)
    assert world.queue.marks_of(2) == world.queue.marks_of(3) == [{"reason": "daily_cap"}]
    assert world.queue.row(2).state == "queued"


async def test_twenty_per_pass(world: World) -> None:
    for n in range(1, 26):
        world.queue.add(n)
    result = await worker.run_pass()
    assert world.read == list(range(1, 21)) and result.prs_read == 20
    assert all(world.queue.marks_of(n) == [] for n in range(21, 26))


async def test_failed_reads_count_against_the_twenty_per_pass(world: World) -> None:
    """Fails when a read that failed after its model calls is not counted against the
    pass's 20: a provider outage would let one trunk call the model for 100 PRs a pass."""
    world.answer = lambda n: _report(error="no window read")
    for n in range(1, 26):
        world.queue.add(n)
    await worker.run_pass()
    assert world.read == list(range(1, 21))
    assert all(world.queue.marks_of(n) == [] for n in range(21, 26))


async def test_a_failed_read_counts_against_the_daily_cap_in_its_pass(world: World) -> None:
    world.queue.today = settings.code_pr_decisions_max_per_day - 1
    world.answer = lambda n: _report(error="no window read")
    for n in (1, 2):
        world.queue.add(n)
    result = await worker.run_pass()
    assert world.read == [1] and result.prs_skipped_daily_cap == 1
    assert world.queue.marks_of(2) == [{"reason": "daily_cap"}]


async def test_the_queue_reads_see_this_worker_s_marks(world: World) -> None:
    """Fails when a read of the queue may miss a mark this worker wrote a moment ago on
    another replica: the daily cap would miss the PRs it read, and a row it marked would
    come due again."""
    world.queue.add(1)
    await worker.run_pass()
    assert world.queue.sequential == {"due": True, "read_today": True, "heads": True}


async def test_cost_cap_flushes_then_waits(world: World) -> None:
    """Fails when the cap is read before the spend so far is flushed, a capped PR is read,
    or the cap is read again for each PR once it is reached."""
    world.over_cap = True
    world.queue.add(1)
    world.queue.add(2)
    result = await worker.run_pass()
    assert world.read == [] and result.prs_skipped_cost_cap == 2
    assert world.queue.marks_of(1) == [{"reason": "cost_cap"}]
    # read once: a cap reached stays reached for the rest of the trunk's pass
    assert len(world.cap_calls) == 1 and world.cap_calls[0]["flushed_before"] == 1


async def test_unreadable_cap_counts_as_reached(world: World) -> None:
    """Fails when a cap that could not be read lets the PR through: the worker asks with
    `fail_open=False`, so an unread cap answers reached."""
    world.queue.add(1)
    await worker.run_pass()
    assert world.cap_calls == [
        {"flushed_before": 1, "operation": "worker.pr_decisions", "fail_open": False}
    ]


async def test_no_model_waits_without_a_call(world: World) -> None:
    world.model = False
    world.queue.add(1)
    world.queue.add(2, days_ago=8)
    result = await worker.run_pass()
    assert world.read == [] and result.prs_skipped_no_model == 2
    assert world.queue.marks_of(1) == [{"reason": "no_model"}]
    (aged,) = world.queue.marks_of(2)
    assert (aged["state"], aged["reason"]) == ("skipped", "no_model") and _blank(aged)


@pytest.mark.parametrize("how", ["answered", "report", "raise"])
async def test_none_applied_while_a_pr_is_read_counts_no_attempt(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """LOOM_LLM_PROVIDER=none applied while a PR is read: it is read with the model it had,
    or, refused as a report or by its client's raise, waits `no_model` with no attempt
    counted; the next PR waits unread. Fails when a refusal counts an attempt or the
    trunk's one check lets the next PR be read."""
    from server.core.errors import LLMDisabledError
    from server.settings import settings

    def answer(n: int) -> ExtractReport:
        monkeypatch.setattr(settings, "llm_provider", "none")
        if how == "raise":
            raise LLMDisabledError("LOOM_LLM_PROVIDER=none")
        return _report("written") if how == "answered" else _report(error="no model")

    world.answer = answer
    world.queue.add(1)
    world.queue.add(2)
    result = await worker.run_pass()
    (first,) = world.read
    (other,) = {1, 2} - {first}
    assert world.queue.marks_of(other) == [{"reason": "no_model"}]
    if how == "answered":
        assert world.queue.row(first).state == "read" and result.prs_skipped_no_model == 1
    else:
        assert world.queue.marks_of(first) == [{"reason": "no_model"}]
        assert world.queue.row(first).state == "queued" and result.prs_skipped_no_model == 2


async def test_failure_retries_then_retries_over(world: World) -> None:
    """Fails when a read whose report carries an error is marked read, counts no attempt,
    or is retried past 7 days."""
    world.answer = lambda n: _report(error="no window read")
    world.queue.add(1, days_ago=2)
    world.queue.add(2, days_ago=8)
    result = await worker.run_pass()
    assert world.queue.marks_of(1) == [{"attempts": 1}]
    assert world.queue.row(1).state == "queued"
    (over,) = world.queue.marks_of(2)
    assert (over["state"], over["reason"], over["attempts"]) == ("skipped", "retries_over", 1)
    assert _blank(over)
    assert (result.prs_read, result.prs_retries_over) == (0, 1)


async def test_a_refused_window_fails_the_read_and_a_permanent_refusal_does_not(
    world: World,
) -> None:
    world.answer = lambda n: (
        _report("written", dropped=[Dropped("s", "provider error", refused=True)])
        if n == 1
        else _report("written", dropped=[Dropped("s", "BLACKLISTED", refused=True, permanent=True)])
    )
    world.queue.add(1)
    world.queue.add(2)
    await worker.run_pass()
    assert world.queue.marks_of(1) == [{"attempts": 1}]
    assert world.queue.row(2).state == "read"


async def test_a_retire_step_refused_for_now_fails_the_read_and_a_standing_refusal_does_not(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a retire step a provider error stopped, or one the server refused for
    the moment (a busy pool), is marked read (the decision the description no longer
    states would stay), or one every later read gets too, such as the delete of a locked
    decision, holds the PR for a week of reads that each get the same refusal, or leaves
    no line in the log."""
    world.answer = lambda n: _report(
        "written",
        refused=[
            {
                1: "decision:00000000000000a1: failed: TimeoutError",
                2: "decision:00000000000000a2: refused: LOCKED",
                3: "decision:00000000000000a3: refused: OVERLOADED",
            }[n]
        ],
    )
    for n in (1, 2, 3):
        world.queue.add(n)
    with caplog.at_level(logging.INFO):
        result = await worker.run_pass()
    assert world.queue.marks_of(1) == world.queue.marks_of(3) == [{"attempts": 1}]
    assert world.queue.row(1).state == world.queue.row(3).state == "queued"
    (mark,) = world.queue.marks_of(2)
    assert (mark["state"], mark["attempts"]) == ("read", 1) and result.prs_read == 1
    assert "#2 read; refusals stand: decision:00000000000000a2: refused: LOCKED" in caplog.text


async def test_a_person_s_review_is_not_logged_as_a_refusal(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a candidate a person marked wrong, which is not mined again, is logged
    among the refusals that stand on a read PR."""
    reviewed = Dropped("s", "a person marked this decision wrong", permanent=True)
    world.answer = lambda n: _report("written", dropped=[reviewed])
    world.queue.add(1)
    with caplog.at_level(logging.INFO):
        await worker.run_pass()
    assert world.queue.row(1).state == "read"
    assert "refusals stand" not in caplog.text


async def test_an_unwritten_edge_fails_the_read(world: World) -> None:
    """Fails when a read whose lineage edge was not written is marked read: nothing would
    write the edge, and the row would no longer read as the extractor's."""
    world.answer = lambda n: _report("written", edges_unwritten=["k: failed: ClickHouseError"])
    world.queue.add(1)
    result = await worker.run_pass()
    assert world.queue.marks_of(1) == [{"attempts": 1}]
    assert world.queue.row(1).state == "queued" and result.prs_read == 0


async def test_a_raising_read_counts_an_attempt_and_the_next_pr_is_read(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    def answer(n: int) -> ExtractReport:
        if n == 7:
            raise RuntimeError("quote of the body")
        return _report("written")

    world.answer = answer
    world.queue.add(7)
    world.queue.add(8)
    with caplog.at_level(logging.DEBUG):
        result = await worker.run_pass()
    assert world.queue.marks_of(7) == [{"attempts": 1}]
    assert world.queue.row(7).state == "queued" and world.queue.row(8).state == "read"
    assert result.errors == [f"{world.entries[0].label}#7: RuntimeError"]
    assert "quote of the body" not in caplog.text and "RuntimeError" in caplog.text


async def test_a_raise_after_the_report_fails_the_read(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a read that raised after the extractor returned its report is marked
    read: the PR would never be read again."""

    async def finish(writes: Any) -> None:
        raise RuntimeError("quote of the body")

    monkeypatch.setattr(worker, "finish_writes", finish)
    world.queue.add(7)
    with caplog.at_level(logging.DEBUG):
        result = await worker.run_pass()
    assert world.read == [7] and world.queue.marks_of(7) == [{"attempts": 1}]
    assert world.queue.row(7).state == "queued" and result.prs_read == 0
    assert result.errors == [f"{world.entries[0].label}#7: RuntimeError"]
    assert "quote of the body" not in caplog.text


async def test_a_trunk_error_records_no_pr_text(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a trunk's failure, such as a mark of a queued row that still holds its
    text, puts the error's message, which may quote the title or description, in the
    pass's errors, its noted failures (the supervisor's log and ledger row) or the log."""

    async def mark(ch: Any, row: ReadRow, **changes: Any) -> ReadRow:
        raise RuntimeError(f"cannot insert {row.title}: {row.body}")

    monkeypatch.setattr(store, "mark", mark)
    world.switch = replace(world.switch, read_back=False)
    world.queue.add(1)
    with caplog.at_level(logging.DEBUG), pass_context.ensure_pass(worker.WORKER) as ctx:
        result = await worker.run_pass()
    assert result.errors == [f"{world.entries[0].label}: RuntimeError"]
    assert ctx.count == 1
    assert not any("Retry with backoff" in msg for _, _, msg in ctx.failures)
    assert "Retry with backoff" not in caplog.text


async def test_a_raising_read_ages_out_retries_over(world: World) -> None:
    def answer(n: int) -> ExtractReport:
        raise RuntimeError("boom")

    world.answer = answer
    world.queue.add(7, days_ago=8)
    result = await worker.run_pass()
    (mark,) = world.queue.marks_of(7)
    assert (mark["state"], mark["reason"]) == ("skipped", "retries_over") and _blank(mark)
    assert result.prs_retries_over == 1


@pytest.mark.parametrize(
    "error", [customer.ModelCallsDisabled("off"), leases.LeaseBusy("code_pr_decisions:x")]
)
async def test_holds_and_a_lost_lease_are_not_counted_as_failures(
    world: World, error: Exception
) -> None:
    def answer(n: int) -> ExtractReport:
        raise error

    world.answer = answer
    world.queue.add(1)
    result = await worker.run_pass()
    assert world.queue.marks == [] and result.errors == []


async def test_due_binds_now_and_the_retry_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the backoff wait the statement binds is not the domain's, or `now_ns`
    is not the time of the read."""
    import time

    seen: list[tuple[str, dict[str, Any]]] = []

    class Ch:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            seen.append((sql, params))
            return []

    monkeypatch.setattr(time, "time_ns", lambda: 1_700_000_000_000_000_000)
    assert await store.due(Ch(), ORG, TRUNK, now_ns=time.time_ns(), limit=100) == []
    ((sql, params),) = seen
    assert "FINAL" in sql and "state = 'queued'" in sql
    assert params["now_ns"] == 1_700_000_000_000_000_000
    assert (params["base_ns"], params["max_ns"]) == (RETRY_BASE_S * 10**9, RETRY_MAX_S * 10**9)
    assert (params["org"], params["ns"], params["limit"]) == (ORG, TRUNK, 100)


async def test_the_worker_reads_due_with_now(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker.time, "time_ns", lambda: 42)
    world.queue.add(1)
    await worker.run_pass()
    assert world.queue.due_calls == [{"now_ns": 42, "limit": worker.DUE_READ}]


async def test_already_recorded_is_counted(world: World) -> None:
    world.answer = lambda n: _report("already_recorded")
    world.queue.add(1)
    result = await worker.run_pass()
    assert (result.decisions_already_recorded, result.decisions_written) == (1, 0)
    (mark,) = world.queue.marks_of(1)
    assert (mark["state"], mark["decisions_written"], mark["decisions_already_in_block"]) == (
        "read",
        0,
        0,
    )


async def test_read_counts_each_action(world: World) -> None:
    world.answer = lambda n: _report(
        "written", "revised", "already_in_block", retired=["a"], replaced=["b -> c"]
    )
    world.queue.add(1)
    result = await worker.run_pass()
    assert (result.prs_read, result.decisions_written, result.decisions_revised) == (1, 1, 1)
    assert (result.decisions_already_in_block, result.decisions_retired) == (1, 2)
    (mark,) = world.queue.marks_of(1)
    assert (mark["decisions_written"], mark["decisions_already_in_block"]) == (1, 1)
    assert mark["attempts"] == 1 and mark["read_at"] is not None


async def test_marked_read_only_after_writes_finish(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the row is marked read before the extractor's write units finished: a
    crash between the two would leave writes no rerun reconciles."""
    real_mark = world.queue.mark

    async def mark(ch: Any, row: ReadRow, **changes: Any) -> ReadRow:
        world.order.append("mark")
        return await real_mark(ch, row, **changes)

    monkeypatch.setattr(store, "mark", mark)
    world.queue.add(1)
    await worker.run_pass()
    assert world.order == ["extract 1", "finish", "mark"]


async def test_held_org_stops_the_trunk(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a held org's PR is marked, or the hold stops the other trunks."""
    world.entries = [_entry(), _entry("code-site")]

    async def due(ch: Any, org: str, ns: str, **kwargs: Any) -> list[ReadRow]:
        # Each trunk owns its copy of the rows the queue double shares.
        rows = await world.queue.due(ch, org, ns, **kwargs)
        return [replace(row, namespace=ns, repo_id=repo_id_of_entry(_entry(ns))) for row in rows]

    monkeypatch.setattr(store, "due", due)
    world.answer = lambda n: (
        _report(held=customer.ModelCallsDisabled("off"), error="held")
        if n == 1
        else _report("written")
    )
    world.queue.add(1)
    world.queue.add(2)
    result = await worker.run_pass()
    # the trunk stopped at PR 1; the second trunk read the queue the stand-in shares
    assert world.read == [1, 1]
    assert world.queue.marks == [] and result.errors == []


async def test_newest_body_wins(world: World) -> None:
    """Fails when an older body of a PR is read, or a skipped one keeps its text."""
    world.queue.add(7, body=BODY, days_ago=0.1)
    newer = BODY + "Each retry waits twice as long as the one before."
    world.queue.add(7, body=newer)
    result = await worker.run_pass()
    assert world.read == [7] and result.prs_skipped_replaced == 1
    old, new = world.queue.marks_of(7)
    assert (old["state"], old["reason"]) == ("skipped", "replaced") and _blank(old)
    assert new["state"] == "read" and _blank(new)
    assert world.queue.rows[(7, sha256_text(newer), 0)].state == "read"


async def test_an_older_body_due_after_the_newer_was_read_is_replaced(world: World) -> None:
    a = world.queue.add(7, body=BODY, days_ago=0.1, attempts=1)
    b = world.queue.add(7, body=BODY + "Each retry waits twice as long.")
    world.queue.rows[_key(b)] = replace(b, state="read", title="", body="", block_claims=())
    world.queue.due_answer = [a]
    result = await worker.run_pass()
    assert world.read == [] and result.prs_skipped_replaced == 1
    (mark,) = world.queue.marks_of(7)
    assert (mark["state"], mark["reason"]) == ("skipped", "replaced") and _blank(mark)


async def test_a_limit_cut_between_two_bodies_replaces_the_older(world: World) -> None:
    a = world.queue.add(7, body=BODY, days_ago=0.1)
    world.queue.add(7, body=BODY + "Each retry waits twice as long.")
    world.queue.due_answer = [a]  # B past the LIMIT
    await worker.run_pass()
    assert world.read == []
    assert world.queue.marks_of(7)[0]["reason"] == "replaced"
    world.queue.due_answer = None
    await worker.run_pass()
    assert world.read == [7]


async def test_read_and_skipped_rows_hold_no_pr_text(world: World) -> None:
    """Fails when a mark that ends a row (read, too short, replaced, retries over, a wait
    aged out) leaves the PR's title, description or block claims in the queue."""
    world.queue.add(1)
    world.queue.add(2, body="Retry with backoff")
    world.queue.add(3, days_ago=0.1)
    world.queue.add(3, body=BODY + "Each retry waits twice as long.")
    world.queue.add(4, days_ago=8)
    world.answer = lambda n: _report(error="no window read") if n == 4 else _report("written")
    await worker.run_pass()
    world.model = False
    world.queue.add(5, days_ago=8)
    await worker.run_pass()
    ended = [c for _n, c in world.queue.marks if c.get("state") in ("read", "skipped")]
    assert {(c["state"], c.get("reason")) for c in ended} == {
        ("read", ""),
        ("skipped", "too_short"),
        ("skipped", "replaced"),
        ("skipped", "retries_over"),
        ("skipped", "no_model"),
    }
    assert all(_blank(c) for c in ended)


async def test_cost_event_per_pr(world: World) -> None:
    world.queue.add(1)
    world.queue.add(2)
    result = await worker.run_pass()
    assert [e["operation"] for e in world.events] == ["worker.pr_decisions"] * 2
    assert all(e["org"] == ORG and e["namespace"] == TRUNK for e in world.events)
    assert result.cost_micro_usd == 4000


async def test_logs_hold_no_body_text(world: World, caplog: pytest.LogCaptureFixture) -> None:
    world.answer = lambda n: _report(error="no window read")
    world.queue.add(1)
    with caplog.at_level(logging.DEBUG):
        await worker.run_pass()
    assert "fixed delay" not in caplog.text and "Retry with backoff" not in caplog.text


async def test_a_pass_with_no_switch_row_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], PrDecisionsState]:
        return {}

    monkeypatch.setattr(pr_decisions_state, "read_states", none)
    world.queue.add(1)
    result = await worker.run_pass()
    assert world.queue.due_calls == [] and result.trunks == 0


async def test_a_lost_lease_stops_the_trunk(world: World) -> None:
    world.held = False
    world.queue.add(1)
    await worker.run_pass()
    assert world.read == [] and world.queue.marks == []


async def test_a_cut_pass_resumes_at_the_cut_org_s_trunk_when_two_orgs_share_its_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the cursor names a trunk by its namespace alone: with two orgs' trunks on
    `code-shop`, a pass the budget cut before the second resumes at the first, and the
    second is starved."""
    world.entries = [_entry(), replace(_entry(), org="globex")]
    visits: list[tuple[str, str]] = []  # (trunk, the cursor while it is read)

    async def trunk(cfg: Any, switch: Any, budget: Any, result: Any) -> None:
        ctx = pass_context.current()
        assert ctx is not None
        visits.append((cfg.label, ctx.cursor))

    class Budget:
        def __init__(self, trunks: int) -> None:
            self.left = trunks

        def exhausted(self) -> bool:
            self.left -= 1
            return self.left < 0

    async def one_pass(cursor: str, trunks: int) -> tuple[worker.PassResult, str]:
        monkeypatch.setattr(worker, "_pass_budget", lambda: Budget(trunks))
        ctx = pass_context.begin(worker.WORKER, resume_cursor=cursor)
        try:
            return await worker.run_pass(), ctx.cursor
        finally:
            pass_context.clear()

    monkeypatch.setattr(worker, "_trunk", trunk)
    cut, cursor = await one_pass("", trunks=1)
    assert visits == [("acme/code-shop", "globex/code-shop")]
    assert cursor == "globex/code-shop" and cut.note.endswith("starts at globex/code-shop")
    visits.clear()
    _, cursor = await one_pass(cursor, trunks=2)
    assert visits == [("globex/code-shop", "acme/code-shop"), ("acme/code-shop", "acme/code-shop")]
    assert cursor == "acme/code-shop"


async def test_public_counts_are_registered() -> None:
    from dataclasses import fields

    from server.workers.status import PUBLIC_COUNTS

    counted = {f.name for f in fields(worker.PassResult) if f.type == "int"} - {"trunks"}
    assert PUBLIC_COUNTS[worker.WORKER] == counted


async def test_a_pass_stops_starting_prs_at_three_quarters_of_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass budget is not read from `code_pr_decisions_interval_seconds`,
    the interval the supervisor runs the worker at and derives its deadline from."""
    from server.workers.registry import worker_spec

    monkeypatch.setattr(settings, "code_pr_decisions_interval_seconds", 120)
    spec = worker_spec(worker.WORKER)
    assert spec.interval_seconds == 120
    budget = worker._pass_budget()
    # The budget adds to the real monotonic clock, so the difference can lose its last bit.
    assert budget.stop_after - budget.started == pytest.approx(0.75 * spec.deadline_seconds())


_FORK = "https://api.github.com/repos/fork/shop"
_FORK_PR: dict[str, Any] = {
    "number": 7,
    "title": "Retry with backoff",
    "user": {"login": "ana"},
    "body": WORDS * 6,
    "merged_at": "2026-09-01T00:00:00Z",
    "updated_at": "2026-09-01T00:00:00Z",
    "base": {"ref": "main"},
    "author_association": "OWNER",
}


def _forked(world: World, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[str]:
    """The trunk's entry, named after the original, fetches the fork, whose API answers each
    path from `answers` (an int is a refusal of that status); PR 7 of the original, of the
    text of `_FORK_PR`, is queued. The paths asked are returned."""
    asked: list[str] = []

    async def get(url: str, _token: str, _params: Any = None) -> Any:
        asked.append(url.removeprefix(_FORK))
        if isinstance(answer := answers[asked[-1]], int):
            raise GitHubError("refused", status=answer)
        return answer

    async def keep_out(_org: str, _ns: str) -> Any:
        kept = {speaker_key("uid", "github:kept-out")}
        return SimpleNamespace(entries=("kept",), named_by=lambda keys, _at: kept & set(keys))

    monkeypatch.setattr("server.clients.github._get", get)
    monkeypatch.setattr(suppression, "suppressor", keep_out)
    remote = "https://github.com/fork/shop.git"
    world.entries = [replace(world.entries[0], git_remote=remote, git_branch="main")]
    world.queue.add(
        7,
        strip_for_read_back("Retry with backoff", WORDS * 6),
        repo_id=repo_id_of_entry(world.entries[0]),
    )
    return asked


@pytest.mark.parametrize(
    ("theirs", "read"),
    [
        ({}, True),
        ({"merged_at": None}, False),
        ({"title": "Another change"}, False),
        ({"base": {"ref": "release"}}, False),
        ({"merged_at": "2025-12-31T23:59:59Z"}, False),  # before read-back was turned on
        ({"user": {"login": "kept-out"}}, False),
        (None, False),
    ],
)
async def test_the_remotes_own_pull_request_is_what_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch, theirs: dict[str, Any] | None, read: bool
) -> None:
    """An entry named after the original whose remote is the fork: PR 7 of the original,
    queued before, is read as the fork's PR 7, with its files and block, where the fork has
    one of the same text that its sync would queue."""
    texts: list[Any] = []
    extract = worker.extract_pr

    async def heard(org: str, trunk: str, pr: Any, **kw: Any) -> ExtractReport:
        texts.append(pr)
        return await extract(org, trunk, pr, **kw)

    monkeypatch.setattr(worker, "extract_pr", heard)
    pull = 404 if theirs is None else {**_FORK_PR, **theirs}
    files = [{"filename": "fork/new.py"}]
    _forked(world, monkeypatch, {"/pulls/7": pull, "/pulls/7/files": files, "": {"id": 1}})
    result = await worker.run_pass()
    assert (world.read, result.errors) == ([7] if read else [], [])
    assert [(t.repo, t.files, t.block_claims, t.author_association) for t in texts] == (
        [("github.com/fork/shop", ("fork/new.py",), (), "OWNER")] if read else []
    )
    assert result.prs_skipped_replaced == (0 if read else 1)
    row = world.queue.row(7)
    assert (row.state, row.body) == ("read" if read else "skipped", "")


async def test_a_forgejo_fork_under_its_originals_name_is_cited_by_its_remote(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the citation names the original, or has no host: the lineage readers take
    such an address for a document that is gone."""
    cited: list[str] = []

    async def extract(org: str, trunk: str, pr: Any, **kw: Any) -> ExtractReport:
        cited.append(pr_citation(pr.repo, pr.number))
        return _report("written")

    monkeypatch.setattr(worker, "extract_pr", extract)
    remote = "ssh://git@git.example.com:2222/fork/shop.git"
    world.entries = [replace(world.entries[0], git_remote=remote, forge="forgejo")]
    world.queue.add(7, repo_id=repo_id_of_entry(world.entries[0]))
    await worker.run_pass()
    assert cited == ["pr:git.example.com/fork/shop#7"] and is_pr_address(cited[0])


@pytest.mark.parametrize(
    "answers",
    [
        {"/pulls/7": 502},
        {"/pulls/7": _FORK_PR, "/pulls/7/files": 404},
        {"/pulls/7": 404, "": 404},  # the token no longer reads the repository
    ],
)
async def test_a_failed_read_of_the_remote_leaves_the_text_queued(
    world: World, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]
) -> None:
    asked = _forked(world, monkeypatch, answers)
    result = await worker.run_pass()
    assert (asked, world.read, result.prs_skipped_replaced) == (list(answers), [], 0)
    row = world.queue.row(7)
    assert (row.state, row.attempts, bool(row.body)) == ("queued", 1, True)


@pytest.mark.parametrize("remote", ["acme/shop", "other/shop"])
async def test_a_queued_description_stays_with_its_repository(
    world: World, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    asked = _forked(world, monkeypatch, {"/pulls/7": _FORK_PR, "/pulls/7/files": []})
    world.entries = [replace(world.entries[0], git_remote=f"https://github.com/{remote}.git")]
    result = await worker.run_pass()
    assert result.prs_skipped_replaced == 1
    assert world.read == asked == []
    assert world.queue.row(7).state == "skipped"


async def test_a_repository_named_as_its_remote_is_not_asked_for_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def get(*_a: Any) -> Any:
        raise AssertionError("GitHub was asked")

    monkeypatch.setattr("server.clients.github._get", get)
    world.queue.add(7)
    result = await worker.run_pass()
    assert (world.read, result.errors) == ([7], [])


async def test_a_sealed_token_leaves_a_fork_waiting_without_an_attempt(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _forked(world, monkeypatch, {})
    world.entries = [replace(world.entries[0], github_token="", github_token_unopened=True)]
    result = await worker.run_pass()
    assert asked == world.read == result.errors == []
    row = world.queue.row(7)
    assert (row.state, row.attempts, bool(row.body)) == ("queued", 0, True)

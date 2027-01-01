"""A source's daily decision mining budget (`server.knowledge.app.mining_budget`) and the
`decision_mining` pass that keeps it: the allowance before each document, a budget of 0,
the UTC day, the spend read once the source's lease is held, what a turn counts of each
document's spend (a cancelled one's included), the rows a spent budget queues and leaves
unchosen, under a read of every replica's writes, the later day's pass that mines them,
and the count of sources queued past the alert days, which reads no row of a source with
budget left or paused. The pass runs over the in-memory world of
test_decision_mining_pass.py."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.core import leases
from server.knowledge.app import decision_mining as dm
from server.knowledge.app import mining_budget
from server.knowledge.app.mining_budget import Allowance, TurnBudget
from server.knowledge.domain import mining
from server.knowledge.store import mining_spend
from server.knowledge.workers.decision_mining import outcome
from server.memory.app.decision_extract import ExtractReport
from server.observability import cost_accumulator
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_decision_mining_pass import (
    _QUEUED_SPENT,
    CHAT,
    DECKS,
    NOTES,
    NOW,
    NS,
    ORG,
    _chat,
    _drive,
    _known,
    _World,
)
from tests.unit.test_decision_mining_pass import world as world  # the fixture

DAY = date(2026, 3, 2)
PAUSED = "00000000-0000-4000-8000-0000000000d3"


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The spend rows `mining_spend.add` writes, each insert's apart."""
    inserts: list[tuple[Any, ...]] = []

    async def add(org: str, ns: str, sid: str, day: date, spends: Any, **_: Any) -> None:
        inserts.append(tuple((org, ns, sid, k, usd, n, day) for k, (usd, n) in spends.items()))

    monkeypatch.setattr(mining_spend, "add", add)
    return inserts


def _budget(usd: float, spent: float = 0.0) -> TurnBudget:
    return TurnBudget(ORG, NS, DECKS, usd, DAY, spent)


# --- The allowance ---


def test_the_allowance_is_the_budget_less_the_day_s_spend_and_the_pass_s(
    written: list[tuple[Any, ...]],
) -> None:
    budget = _budget(1.0, spent=0.25)
    assert budget.left() == Allowance(0.75, "")
    asyncio.run(budget.record({mining_spend.MINING: (0.5, 2), mining_spend.LINEAGE: (0.25, 1)}))
    assert budget.left() == Allowance(0.0, mining.QUEUED_SPENT)
    # One insert for the document, a row a kind.
    assert written == [
        ((ORG, NS, DECKS, "mining", 0.5, 2, DAY), (ORG, NS, DECKS, "lineage", 0.25, 1, DAY))
    ]


def test_a_budget_spent_to_the_cent_leaves_no_float_sliver(
    written: list[tuple[Any, ...]],
) -> None:
    """0.6 + 0.3 + 0.1 sums to 0.9999999999999999 in floats: no document starts on it."""
    budget = _budget(1.0, spent=0.6)
    asyncio.run(budget.record({mining_spend.MINING: (0.3, 1)}))
    asyncio.run(budget.record({mining_spend.LINEAGE: (0.1, 1)}))
    assert budget.left() == Allowance(0.0, mining.QUEUED_SPENT)


def test_a_budget_of_0_pauses_mining_whatever_was_spent() -> None:
    assert _budget(0.0).left() == Allowance(0.0, mining.QUEUED_PAUSED)
    assert _budget(0.0, spent=3.0).left().reason == mining.QUEUED_PAUSED


def test_nothing_to_add_writes_nothing(written: list[tuple[Any, ...]]) -> None:
    budget = _budget(1.0)
    asyncio.run(budget.record({mining_spend.MINING: (0.0, 0), mining_spend.LINEAGE: (0.0, 0)}))
    assert budget.left() == Allowance(1.0, "") and written == []
    asyncio.run(budget.record({mining_spend.MINING: (0.25, 1), mining_spend.LINEAGE: (0.0, 0)}))
    assert written == [((ORG, NS, DECKS, "mining", 0.25, 1, DAY),)]  # no empty lineage row


def test_a_rederivation_s_spend_is_one_row_of_its_kind_and_removal_on_the_utc_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[tuple[Any, ...]] = []

    async def add(*a: Any, **kw: Any) -> None:
        rows.append((*a, kw))

    monkeypatch.setattr(mining_spend, "add", add)
    src: Any = SimpleNamespace(namespace=NS, source_id=DECKS)
    before = datetime.now(UTC).date()
    asyncio.run(mining_budget.record_rederive(ORG, src, 0.25, 1, "rm1"))
    [(org, ns, sid, day, spends, kw)] = rows
    assert (org, ns, sid, spends) == (ORG, NS, DECKS, {mining_spend.REDERIVE: (0.25, 1)})
    assert kw == {"removal_id": "rm1"} and before <= day <= datetime.now(UTC).date()


def test_the_day_s_spend_is_read_for_the_budgeted_kinds_alone() -> None:
    ch = RecordingCH(strict=False)
    asyncio.run(mining_spend.for_day(ORG, [(NS, DECKS)], DAY, ch=ch))
    [(sql, params)] = [(c.sql, c.params) for c in ch.calls]
    assert "sum(spent_usd)" in sql and "kind IN {kinds:Array(String)}" in sql
    assert params["kinds"] == ["mining", "lineage"] and params["day"] == DAY
    assert params["keys"] == [(NS, DECKS)]


def test_the_day_is_the_utc_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the budget's day follows the server's zone: 23:30 at UTC-5 is the next
    UTC day, or when the turn's read may miss a spend another replica took: the turn of
    another process that held the lease before may have written there."""
    from server.core import ch

    late = datetime(2026, 3, 1, 23, 30, tzinfo=timezone(timedelta(hours=-5)))
    assert mining_budget.utc_day(late) == DAY
    reads = []

    async def for_day(org: str, keys: Any, day: date, **_: Any) -> dict[str, float]:
        assert ch.sequential_reads_active()
        reads.append((keys, day))
        return {DECKS: 0.75}

    monkeypatch.setattr(mining_spend, "for_day", for_day)
    opened = asyncio.run(TurnBudget.open(ORG, NS, DECKS, 1.0, late))
    assert reads == [([(NS, DECKS)], DAY)]  # one keyed read for the source's turn
    assert (opened.day, opened.left()) == (DAY, Allowance(0.25, ""))
    # A budget of 0 pauses whatever was spent: nothing to read.
    assert asyncio.run(TurnBudget.open(ORG, NS, NOTES, 0.0, late)).left().reason == "paused"
    assert len(reads) == 1


def test_the_sources_with_nothing_left_are_found_in_one_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = []

    async def for_day(org: str, keys: Any, day: date, **_: Any) -> dict[str, float]:
        reads.append(keys)
        return {DECKS: 1.0, NOTES: 0.5}

    monkeypatch.setattr(mining_spend, "for_day", for_day)
    budgets = [(NS, DECKS, 1.0), (NS, NOTES, 2.0), (NS, "paused", 0.0)]
    noon = datetime(2026, 3, 2, 12, tzinfo=UTC)
    found = asyncio.run(mining_budget.spent(ORG, budgets, noon))
    assert found == {DECKS, "paused"}
    assert reads == [[(NS, DECKS), (NS, NOTES)]]  # a budget of 0 needs no read


def test_a_watch_inside_another_adds_its_spend_and_calls_to_it_once_it_ends() -> None:
    with cost_accumulator.watch_costs() as outer:
        cost_accumulator.report_charge("acme-model", 0.5)
        with cost_accumulator.watch_costs() as inner:
            cost_accumulator.report_charge("acme-model", 0.25)
            cost_accumulator.report_embed("acme-embed", 100)  # no model call
            assert (inner.llm_calls, outer.llm_calls) == (1, 1)  # added once it ends
    assert outer.llm_calls == 2
    assert outer.cost_usd == pytest.approx(0.5 + inner.cost_usd)


def test_a_watch_counts_the_calls_an_accumulator_counts() -> None:
    """Fails when a completion with no token counts in the watch alone: a lineage call of
    none would be taken from the document's mining calls."""
    with cost_accumulator.isolated_op() as acc, cost_accumulator.watch_costs() as watch:
        cost_accumulator.report_llm("acme-model", 0, 0)
        cost_accumulator.report_llm("acme-model", 0, 0, cache_read=40)
        cost_accumulator.report_llm("acme-model", 10, 5)
    assert watch.llm_calls == acc.llm_calls == 2


def test_a_lineage_call_counts_the_model_calls_it_billed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a placement call lost before any reply (a provider error) counts as a
    call: the document's calls would split wrongly between mining and lineage."""
    from server.llm import client as llm_client
    from server.memory.app import decision_extract

    class _Model:
        async def complete(self, system: str, user: str, **_: Any) -> Any:
            cost_accumulator.report_charge("acme-model", 0.25)
            return SimpleNamespace(text="{}", stop_reason="end_turn")

    class _Down:
        async def complete(self, system: str, user: str, **_: Any) -> Any:
            raise httpx.ConnectError("provider down")

    report = ExtractReport("doc", False)
    for llm in (_Model(), _Down()):
        monkeypatch.setattr(llm_client, "get_llm_client", lambda llm=llm: llm)
        asyncio.run(decision_extract._lineage_call(report, "system", "user", "Placement"))
    assert (report.lineage_calls, report.lineage_usd) == (1, pytest.approx(0.25))


# --- The pass ---


def _backlog(world: _World, n: int = 3) -> list[str]:
    """`n` documents written after the source's backlog is known, the last said newest."""
    _known(world)
    uris = [f"u{i}" for i in range(n)]
    for i, uri in enumerate(uris):
        world.write(uri, said=NOW - timedelta(days=n - i))
    return uris


def test_a_spent_budget_queues_the_rest_and_a_later_utc_day_mines_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document past the budget is mined or dropped, when a document started
    under it is not finished (the overshoot is one document's spend), or when the next UTC
    day's pass does not mine what was queued."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _backlog(world)
    result = world.run()
    # 0.6 spent before the second: it starts under the budget and finishes past it.
    assert world.uris_mined() == ["u2", "u1"]
    row = world.table.of("u0")
    assert (row.state, row.reason, row.tries) == ("queued", mining.QUEUED_SPENT, 0)
    assert (result.mined, result.queued, result.waiting) == (2, 1, 0)
    assert outcome(result)["queued"] == 1  # as loom.worker_status reads it
    assert [(k, round(usd, 6), calls) for _o, _n, _s, k, usd, calls, _d in world.spend] == [
        ("mining", 0.6, 2),
        ("mining", 0.6, 2),
    ]
    # Read for the org's sources before choosing, once for the turn, under its lease, and
    # once for the pass's count.
    assert [keys for _day, keys in world.spend_reads] == [[(NS, DECKS)]] * 3
    world.run()  # the same day: nothing more is mined, and the row stays queued
    assert world.uris_mined() == ["u2", "u1"] and world.table.of("u0").state == "queued"
    # Its queued row is not chosen again: no turn of the source reads its budget.
    assert len(world.spend_reads) == 5
    world.shift = timedelta(days=1)
    world.run()
    assert world.uris_mined() == ["u2", "u1", "u0"]
    assert {r.state for r in world.table.rows.values()} == {"mined"}


@pytest.mark.parametrize("n", [3, 2], ids=["before-a-document", "after-the-last"])
def test_the_queue_reads_the_rows_the_turn_settled(
    world: _World, monkeypatch: pytest.MonkeyPatch, n: int
) -> None:
    """Fails when the queue statement reads without sequential consistency, whether a
    document's check or the turn's last document found the budget spent: on a replica
    that missed the row the turn just settled as mined, it would queue that row again at a
    newer version, and a later day would mine it again."""
    from server.core import ch

    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _backlog(world, n)
    sequential: list[bool] = []

    async def queue_ripe(org: str, sid: str, *a: Any, **kw: Any) -> None:
        sequential.append(ch.sequential_reads_active())
        await world.table.queue_ripe(org, sid, *a, **kw)

    monkeypatch.setattr(dm.store, "queue_ripe", queue_ripe)
    world.run()
    assert len(world.mined) == 2 and sequential == [True]


def test_a_turn_reads_its_budget_once_it_holds_the_source_s_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn mines on a spend read before it took the lease: another
    process's turn of the source spent the whole budget in between."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _backlog(world)
    held = leases.cluster_lease  # the world's

    @contextlib.asynccontextmanager
    async def after_another(name: str, **kw: Any) -> AsyncIterator[Any]:
        if name == dm.lease_name(ORG, DECKS):
            day = dm.utc_now().date()
            world.spend.append((ORG, NS, DECKS, "mining", 1.0, 2, day))
        async with held(name, **kw) as lease:
            yield lease

    monkeypatch.setattr(leases, "cluster_lease", after_another)
    result = world.run()
    assert world.mined == [] and result.queued == 3
    assert {r.state for r in world.table.rows.values()} == {"queued"}


def test_a_cancelled_document_s_spend_is_booked(world: _World) -> None:
    """Fails when a run a stop cancels leaves its spend out of the day's: the next read
    would let the source overshoot by it."""
    world.doc_usd = 0.4

    def cancelled(uri: str) -> None:
        raise asyncio.CancelledError

    world.answer = cancelled
    _backlog(world, 1)
    with pytest.raises(asyncio.CancelledError):
        world.run()
    assert [(k, round(usd, 6)) for _o, _n, _s, k, usd, _c, _d in world.spend] == [("mining", 0.4)]


def test_a_document_s_mining_and_lineage_spend_count_before_the_next_document(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lineage calls are left out of the budget, or booked under mining:
    counting 0.2 of each document's 0.5, the pass would mine all three."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 0.9)
    world.doc_usd = 0.5
    world.answer = lambda uri: ExtractReport(uri, False, lineage_usd=0.3, lineage_calls=1)
    _backlog(world)
    world.run()
    assert world.uris_mined() == ["u2", "u1"]
    assert world.table.of("u0").state == "queued"
    booked = [(k, round(usd, 6), calls) for _o, _n, _s, k, usd, calls, _d in world.spend]
    assert booked == [("mining", 0.2, 1), ("lineage", 0.3, 1)] * 2


def test_a_spend_row_that_cannot_be_written_still_holds_the_pass_to_the_budget(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write that fails leaves a kind of the document's spend uncounted:
    counting 0.2 of each document's 0.5, its mining alone, the pass would mine all three."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 0.9)
    world.doc_usd = 0.5
    world.answer = lambda uri: ExtractReport(uri, False, lineage_usd=0.3, lineage_calls=1)
    world.spend_fails = RuntimeError("spend table unwritable")
    _backlog(world)
    result = world.run()
    assert world.uris_mined() == ["u2", "u1"] and world.table.of("u0").state == "queued"
    assert result.errors == [] and world.spend == []


def test_a_source_s_own_budget_overrides_the_deployment_s(world: _World) -> None:
    world.doc_usd = 0.6
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0.5}')
    _backlog(world)
    world.run()
    assert world.uris_mined() == ["u2"]
    assert {world.table.of(u).state for u in ("u1", "u0")} == {"queued"}


def test_a_budget_of_0_queues_every_ripe_row_paused_and_mines_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every ripe pending row of the source is queued, those the batch did not choose
    included, so the queued count holds them all; a paused source is not counted as one
    waiting past the alert days."""
    monkeypatch.setattr(dm, "BATCH", 2)
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0}')
    _backlog(world)
    result = world.run()
    assert world.mined == [] and result.queued == 2
    assert {(r.state, r.reason) for r in world.table.rows.values()} == {
        ("queued", mining.QUEUED_PAUSED)
    }
    counts = asyncio.run(dm.store.counts(ORG, [DECKS]))
    assert (counts[DECKS].queued, counts[DECKS].pending) == (3, 3)
    world.shift = timedelta(days=settings.knowledge_mining_queue_alert_days + 1)
    world.run()
    assert world.mined == [] and world.queued_past == 0


def test_a_source_paused_once_its_budget_was_spent_is_not_counted_past_the_alert_days(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gauge counts the rows a spent budget queued once the source is
    paused: a pass leaves them unchosen, so they keep the reason they were queued for."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _backlog(world)
    world.run()
    assert (world.table.of("u0").state, world.table.of("u0").reason) == _QUEUED_SPENT
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0}')
    world.shift = timedelta(days=settings.knowledge_mining_queue_alert_days + 1)
    world.run()
    assert (world.table.of("u0").state, world.table.of("u0").reason) == _QUEUED_SPENT
    assert world.queued_past == 0


def test_a_paused_source_whose_chosen_rows_all_settle_queues_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn that spent nothing queues the source's rows: a paused chat
    source's documents held for their channel's notice are chosen again after each wait,
    and every such turn would write the source's rows again for nothing."""
    world.sources = [_chat()]
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0}')
    told = {"read_from": "2026-12-01T00:00:00+00:00", "status": "ok", "mining_notice": "pending"}
    world.follow[CHAT] = {"slack_channels": {"C1": told}}
    _known(world)
    world.write("slack://T0ACME01/C1/1765700000.000100", item_type="slack_thread")
    queued: list[str] = []

    async def queue_ripe(org: str, sid: str, *a: Any, **kw: Any) -> None:
        queued.append(sid)
        await world.table.queue_ripe(org, sid, *a, **kw)

    monkeypatch.setattr(dm.store, "queue_ripe", queue_ripe)
    for _turn in range(2):  # the first choice, and the next after its wait
        world.run()
        world.shift += timedelta(seconds=mining.LAST_WAIT_S)
    [row] = world.table.rows.values()
    assert (row.state, row.reason, row.waits) == ("waiting", "pending_notice", 2)
    assert world.mined == [] and queued == []


def test_rows_queued_while_paused_are_queued_for_the_budget_once_it_is_spent(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows a paused source queued keep their reason once a raised budget is
    spent: the batch reaches the newest alone, so an old backlog would never alert."""
    monkeypatch.setattr(dm, "BATCH", 1)
    world.doc_usd = 0.6
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0}')
    _backlog(world)
    world.run()
    assert {r.reason for r in world.table.rows.values()} == {mining.QUEUED_PAUSED}
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0.5}')
    world.run()
    assert world.uris_mined() == ["u2"]
    assert {world.table.of(u).reason for u in ("u1", "u0")} == {mining.QUEUED_SPENT}
    world.shift = timedelta(days=settings.knowledge_mining_queue_alert_days + 1)
    world.spend.append((ORG, NS, DECKS, "mining", 5.0, 1, dm.utc_now().date()))
    world.run()
    assert world.queued_past == 1


def test_the_cap_and_the_holds_are_checked_before_the_budget(world: _World) -> None:
    world.controls_of(world.sources[0], '{"daily_budget_usd": 0}')
    world.over_cap = {(ORG, NS)}
    _backlog(world)
    world.run()
    assert {(r.state, r.reason) for r in world.table.rows.values()} == {("waiting", "over_cap")}


def test_the_gauge_counts_the_sources_queued_for_a_spent_budget_past_the_alert_days(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the age is read from when a document was said (a backlog's documents are
    queued long after), or when a source keeps counting once its rows are mined."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _known(world)
    for i in range(3):  # said long ago: their age is not the queue's
        world.write(f"old{i}", said=NOW - timedelta(days=32 - i))
    world.run()
    assert world.table.of("old0").state == "queued"
    assert world.queued_past == 0
    # Past the alert days, on a day whose budget is spent already: the row stays queued.
    world.shift = timedelta(days=settings.knowledge_mining_queue_alert_days + 1)
    for later in (0, 1):
        day = (dm.utc_now() + timedelta(days=later)).date()
        world.spend.append((ORG, NS, DECKS, "mining", 5.0, 1, day))
    world.run()
    assert world.table.of("old0").state == "queued"
    assert world.queued_past == 1
    # A day with budget left mines it, and the source stops counting.
    world.shift += timedelta(days=2)
    world.run()
    assert world.table.of("old0").state == "mined"
    assert world.queued_past == 0


def test_only_the_process_that_runs_the_deployment_part_counts_the_sources_queued_past(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a workers pod other than the one that runs the deployment-wide part
    exports the alert's count, or one that stopped leading keeps exporting its last."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    _known(world)
    for i in range(3):
        world.write(f"old{i}", said=NOW - timedelta(days=32 - i))
    world.run()  # the two newest spend the budget: the oldest stays queued
    assert world.table.of("old0").state == "queued"
    world.shift = timedelta(days=settings.knowledge_mining_queue_alert_days + 1)
    world.spend.append((ORG, NS, DECKS, "mining", 5.0, 1, dm.utc_now().date()))
    world.run()
    assert world.queued_past == 1
    monkeypatch.setattr(dm.leader, "runs_deployment_part", lambda: False)
    world.run()
    assert world.queued_past == 0


def test_the_alert_count_reads_the_rows_of_the_spent_sources_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the alert's count reads the rows of a chat source or of a source with
    budget left or paused at 0: none of theirs waits for a spent budget, and each pass
    would read them whole again."""
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    notes, paused = _drive("notes", NOTES), _drive("paused", PAUSED)
    world.sources += [notes, paused, _chat()]
    world.controls_of(paused, '{"daily_budget_usd": 0}')
    _known(world)
    for i in range(2):  # 1.2 spent: the budget is spent
        world.write(f"d{i}", said=NOW - timedelta(days=2 - i))
    world.write("n0", src=notes)  # 0.6 spent: budget left
    world.write("p0", src=paused)
    read: list[list[str]] = []
    counts = world.table.counts

    async def counted(org: str, ids: Any, **kw: Any) -> dict[str, Any]:
        read.append(sorted(ids))
        return await counts(org, ids, **kw)

    monkeypatch.setattr(dm.store, "counts", counted)
    world.run()
    assert sorted(world.uris_mined()) == ["d0", "d1", "n0"]
    # The kept counts read every mining source of the org (`keep_counts`), then the
    # alert's count the spent one alone.
    assert read == [sorted([CHAT, DECKS, NOTES, PAUSED]), [DECKS]]
    assert world.queued_past == 0


def test_a_count_that_cannot_be_read_publishes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("table unreadable")

    monkeypatch.setattr(dm.store, "counts", unread)
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 0.5)
    world.doc_usd = 0.6  # the one document spends the budget: its source's rows are read
    _backlog(world, 1)
    world.queued_past = None  # the backlog's pass spent nothing, so it read no row
    result = world.run()
    assert world.uris_mined() == ["u0"] and world.queued_past is None
    # The kept counts fail too; the held chat documents are a read of their own.
    assert result.errors == [f"{ORG}: counts RuntimeError", f"{ORG}: queued counts RuntimeError"]


def test_every_source_of_a_pass_has_its_own_budget(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_mining_daily_budget_usd", 1.0)
    world.doc_usd = 0.6
    notes = _drive("notes", NOTES)
    world.sources.append(notes)
    _known(world)
    for i in range(3):
        world.write(f"d{i}", said=NOW - timedelta(days=3 - i))
        world.write(f"n{i}", src=notes, said=NOW - timedelta(days=3 - i))
    world.run()
    assert sorted(world.uris_mined()) == ["d1", "d2", "n1", "n2"]
    assert world.table.of("d0").state == world.table.of("n0", NOTES).state == "queued"
    first, *turns, counted = [keys for _day, keys in world.spend_reads]
    # One read for the org's sources before choosing, and one for the pass's count.
    assert first == counted == sorted([(NS, DECKS), (NS, NOTES)])
    assert sorted(turns) == [[(NS, DECKS)], [(NS, NOTES)]]

"""A sync turn's draws from the upstream budget, end to end over the page store kind and
the unit suite's in-memory budget store: a store that cannot answer sends nothing and
ends the turn `upstream_budget_unavailable`, even when a kind's own handler swallows the
error; a `Retry-After` pauses the budget, so the next turn sends nothing before it; and a
turn waits for the budget until the pass's end, past its start window. Every other
kind's store-down case lives beside its fixture, as its quiet turn does
(`test_a_turn_whose_budget_store_is_down_sends_nothing`)."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import source_sync
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as source_store
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_notion_source_sync import DS, ORG, PAGE, _detail, _run, _Store
from tests.unit.test_notion_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

KEY = BudgetKey(ORG, "source:id-wiki", "notion", "default")


def test_a_store_that_cannot_answer_sends_nothing_and_ends_the_turn_with_that_reason(
    world: _Store, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.down = True
    result = _run()
    assert world.requests == [] and world.upserts == 0
    detail = _detail(world)
    assert (detail["status"], detail["error"]) == ("upstream_budget_unavailable",) * 2
    assert detail["paused_until"] == ""
    # The pass counts it; the failing-sources read does not list it.
    assert result.failed == 1 and detail["status"] in source_store._PASSED_STATUSES
    # The store answers again: the next pass syncs.
    upstream_budgets.down = False
    _run()
    assert _detail(world)["status"] == "ok" and world.upserts == 3


def test_a_store_lost_mid_turn_ends_it_with_that_reason_when_a_page_s_handler_swallows_it(
    world: _Store, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The data source's listing is the turn's last answer before the store goes away; each
    # page's read then fails inside the kind's own per-page handler.
    def listing(request: httpx.Request) -> httpx.Response:
        upstream_budgets.down = True
        rows = [world.pages[r] for r in world.rows]
        status = {"type": "complete"}
        return httpx.Response(
            200, json={"results": rows, "has_more": False, "request_status": status}
        )

    world.answers[f"/data_sources/{DS}/query"] = listing
    ending = source_sync._budget_ending
    ended: list[str] = []

    def spy(src: KnowledgeSource, turn: source_sync.TurnResult, draws: Any) -> None:
        ended.append(turn.status)
        ending(src, turn, draws)

    monkeypatch.setattr(source_sync, "_budget_ending", spy)
    _run()
    # Each page's handler kept the error, and the kind ended its turn `failed`.
    assert ended == ["failed"]
    sent = [r.url.path for r in world.requests]
    assert sent[-1].endswith(f"/data_sources/{DS}/query")  # nothing after it
    detail = _detail(world)
    assert detail["status"] == "upstream_budget_unavailable" and detail["paused_until"] == ""


def test_a_retry_after_records_when_the_turn_continues_and_the_next_turn_sends_nothing(
    world: _Store, upstream_budgets: FakeBudgets
) -> None:
    world.answers[f"/pages/{PAGE}"] = httpx.Response(429, headers={"Retry-After": "30"})
    before = time.time()
    _run()
    detail = _detail(world)
    assert detail["status"] == "rate_limited"
    paused = datetime.fromisoformat(detail["paused_until"]).timestamp()
    assert before + 29 <= paused <= time.time() + 31
    assert upstream_budgets.paused(KEY) == pytest.approx(30, abs=1)
    # Within the pause, the next turn's first draw is refused past its longest wait.
    world.requests.clear()
    _run()
    assert world.requests == []
    assert _detail(world)["status"] == "rate_limited"


def test_a_refusal_after_the_pass_stops_starting_work_is_waited_out(
    world: _Store,
    upstream_budgets: FakeBudgets,
    budget_waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pass's start window ends while the turn reads its page: the turn runs on to the
    # pass's end, and the budget's spacing before each later request is waited out, never
    # a rate limit.
    budget = source_sync._budget()
    monkeypatch.setattr(source_sync, "_budget", lambda: budget)
    page = world.pages[PAGE]

    def window_ends(request: httpx.Request) -> httpx.Response:
        monkeypatch.setattr(upstream_draw, "_monotonic", lambda: budget.stop_after + 1)
        return httpx.Response(200, json=page)

    world.answers[f"/pages/{PAGE}"] = window_ends
    _run()
    assert _detail(world)["status"] == "ok" and world.upserts == 3
    # Each request after the first waited one documented spacing, the window's end or not.
    assert budget_waits == pytest.approx([0.35] * (len(world.requests) - 1))

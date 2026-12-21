"""A bot's daily cost bound (`server.observability.budget.admit_bot`): read from the spend
rollup's bot rows and the ledger rows its last refresh has not folded, per (org, bot), from
one process entry; at or past the bound the call answers 429 `bot_daily_cost`, and a spend
that cannot be read answers 503 `bot_spend_unread` rather than letting the call through."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from server.core.bot_quota import BotQuota
from server.core.errors import BackendUnavailableError, RateLimitedError
from server.core.ratelimit import Limiter
from server.observability import budget
from server.settings import settings

ORG = "acme"


class _CH:
    """Answers the bot spend statement with `spent` per bot; `down` fails it."""

    def __init__(self) -> None:
        self.spent: dict[str, float] = {}
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.down = False

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.reads.append((sql, params))
        if self.down:
            raise RuntimeError("ch down")
        return {"spent": self.spent.get(params["bot"], 0.0)}


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH()
    limiter = Limiter()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr("server.core.ratelimit.get_limiter", lambda: limiter)
    monkeypatch.setattr(settings, "budget_spend_cache_seconds", 60.0)
    monkeypatch.setattr(settings, "budget_spend_stale_seconds", 600.0)
    limiter.set_bot_quota(ORG, "b1", BotQuota(daily_cost_usd=20.0))
    budget._bot_spends.clear()
    yield client
    budget._bot_spends.clear()


def _age(bot: str, seconds: float) -> None:
    entry = budget._bot_spends.get((ORG, bot))
    assert entry is not None
    budget._bot_spends.put((ORG, bot), replace(entry, read_at=entry.read_at - seconds))


def test_the_statement_reads_the_bot_rows_and_the_ledger_rows_naming_the_bot() -> None:
    sql = " ".join(budget.BOT_SPEND_SQL.split())
    assert "namespace = '' AND scope = 'b' AND user_id = {bot:String}" in sql
    assert "bot = {bot:String}" in sql and "ingested_at > mark" in sql
    assert "org = {org:String}" in sql


def test_under_the_bound_the_call_passes_and_at_it_answers_429(ch: _CH) -> None:
    ch.spent["b1"] = 19.99
    asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    budget._bot_spends.clear()
    ch.spent["b1"] = 20.0
    with pytest.raises(RateLimitedError) as caught:
        asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["bot"], detail["limit_usd"]) == ("bot_daily_cost", "b1", 20.0)
    assert ch.reads[-1][1] == {"org": ORG, "bot": "b1"}


def test_a_fresh_entry_answers_with_no_read(ch: _CH) -> None:
    for _ in range(3):
        asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    assert len(ch.reads) == 1


def test_an_unread_spend_refuses_and_a_stale_entry_still_answers(ch: _CH) -> None:
    ch.down = True
    with pytest.raises(BackendUnavailableError) as caught:
        asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    assert caught.value.to_detail()["reason"] == "bot_spend_unread"
    assert caught.value.to_detail()["retry_after_s"] == 5
    ch.down = False
    ch.spent["b1"] = 25.0
    with pytest.raises(RateLimitedError):
        asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    # Past the fresh window, within the stale one: the entry answers while a read runs.
    _age("b1", 120.0)
    ch.down = True

    async def stale_answer() -> None:
        with pytest.raises(RateLimitedError):
            await budget.admit_bot(ORG, "b1", "memory.search")
        await asyncio.sleep(0)

    asyncio.run(stale_answer())


def test_a_bot_with_no_cost_bound_reads_nothing(ch: _CH) -> None:
    asyncio.run(budget.admit_bot(ORG, "b2", "memory.search"))
    asyncio.run(budget.admit_bot("other", "b1", "memory.search"))
    assert ch.reads == []


def test_forgetting_an_org_drops_its_bots_entries(ch: _CH) -> None:
    asyncio.run(budget.admit_bot(ORG, "b1", "memory.search"))
    assert (ORG, "b1") in budget._bot_spends
    budget.forget_org(ORG)
    assert (ORG, "b1") not in budget._bot_spends

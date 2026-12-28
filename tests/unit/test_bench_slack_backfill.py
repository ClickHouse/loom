"""bench/slack_backfill.py — the virtual-clock backfill against a stub that enforces
Slack's tiers: Loom's documented pacing meets no 429 as the token's only client, and a
second client of the app makes turns end on Retry-After while the backfill still
finishes."""

from __future__ import annotations

import pytest

from bench import slack_backfill as sb
from server.clients import slack, upstream_draw
from server.core import upstream_budget


def _shape(**kw: float) -> sb.Shape:
    base = {"channels": 2, "messages": 20, "thread_share": 0.3, "replies": 3, "members": 12}
    return sb.Shape(**(base | kw), days=3)  # type: ignore[arg-type]


async def test_a_sole_client_is_never_throttled_and_reads_every_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shape = _shape()
    sims: list[sb.Sim] = []
    report = sb.report
    monkeypatch.setattr(
        sb, "report", lambda name, sh, sim, wall: sims.append(sim) or report(name, sh, sim, wall)
    )
    out = await sb.simulate("t", shape)
    assert out["done"] and out["throttled_429"] == {}
    ws = sb.Workspace(shape)
    start = int(sb.START // sb.DAY_S)
    # Every thread of the days below the start, which the walks read down to the floor.
    walked = {
        f"{cid}/{sb.ts_text(at)}"
        for ch, cid in enumerate(shape.channel_ids())
        for day in range(start - shape.days, start)
        for at, i in ws.day(ch, day)
        if ws.replies_of(ch, day, i)
    }
    assert walked and walked <= sims[0].threads


async def test_another_client_on_the_tier_ends_turns_on_retry_after() -> None:
    out = await sb.simulate("t", _shape(foreign_per_minute=40))
    assert out["done"]
    assert out["throttled_429"].get("conversations.replies", 0) > 0
    assert out["turns"].get("rate_limited", 0) > 0


async def test_the_simulation_puts_the_real_clock_store_and_client_back() -> None:
    before = (upstream_draw._sleep, upstream_draw._monotonic, upstream_budget._store)
    client = slack.get_client
    await sb.simulate("t", _shape(channels=1, messages=4))
    assert (upstream_draw._sleep, upstream_draw._monotonic, upstream_budget._store) == before
    assert slack.get_client is client


async def test_the_stub_refuses_past_a_tier_with_the_wait_until_the_window_frees() -> None:
    clock = sb.Clock()
    stub = sb.Stub(clock, sb.Workspace(_shape()))
    for _ in range(sb.TIER_PER_MINUTE["conversations.history"]):
        assert stub.admit("conversations.history") is None
        clock.now += 0.5
    assert stub.admit("conversations.history") == 35  # the first call leaves at 60 s
    clock.now += 35
    assert stub.admit("conversations.history") is None

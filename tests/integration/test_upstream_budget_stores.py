"""The upstream budget on both of its stores: Postgres rows under the Postgres authority, in a
database of each test's own (LOOM_PG_DSN), and KeeperMap keys under the ClickHouse authority
(LOOM_CH_HOST). A budget outlives the process that wrote it, method classes draw apart, a
pause refuses every draw and the learned rate climbs back a step a clean window, two
principals share the rate, and processes drawing at three times the rate together never
pass it (server/core/upstream_budget.py, docs/architecture/upstream-budgets.md)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from server.core import ch, gcra, pg, upstream_budget
from server.core.upstream_budget import BudgetKey, Declared, Deny, Grant, Unavailable
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import FleetPlan, in_process, mode_env, run_fleet
from tests.integration.upstream_fake import UpstreamFake, UpstreamPlan

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["postgres", "clickhouse"])
async def store_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, str]]:
    """This process on the mode's store, and the environment a child process takes."""
    if request.param == "postgres":
        async with own_database(journal=False, threads_copied=False) as dsn:
            await pg.close_pool()
            monkeypatch.setattr(settings, "storage_authority", "postgres")
            monkeypatch.setattr(settings, "pg_dsn", dsn)
            monkeypatch.setattr(pg, "_expected", None)
            try:
                yield mode_env("postgres", dsn)
            finally:
                await pg.close_pool()
        return
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    client = ch.get_client()
    await client.connect()
    try:
        yield mode_env("clickhouse")
    finally:
        await client.disconnect()


def _key(method_class: str = "search") -> BudgetKey:
    return BudgetKey(unique_org("budget"), "cred-1", "docs", method_class)


async def _state(key: BudgetKey) -> upstream_budget.BudgetState:
    found = await upstream_budget.states_for(key.org, [(key.credential_id, key.upstream)])
    [state] = [s for s in found[(key.credential_id, key.upstream)] if s.key == key]
    return state


async def test_budget_survives_restart(store_env: dict[str, str]) -> None:
    key = _key()
    parts = (key.org, key.credential_id, key.upstream, key.method_class)
    with UpstreamFake() as upstream:
        upstream.configure(UpstreamPlan(rps=10.0, headers="ietf"))
        upstream.throttle_next(120)
        written = await asyncio.to_thread(
            in_process, store_env, "call_and_report", parts, upstream.url, (10.0, None)
        )
    read = await asyncio.to_thread(in_process, store_env, "state", parts)
    assert written["learned_rps"] == 5.0 and written["throttled_24h"] == 1
    assert written["paused_until"] - time.time() == pytest.approx(120, abs=10)
    assert read["learned_rps"] == written["learned_rps"]
    assert read["paused_until"] == pytest.approx(written["paused_until"], abs=0.001)
    assert read["rate_rps"] == 5.0 and read["throttled_24h"] == 1


async def test_method_classes_separate(store_env: dict[str, str]) -> None:
    # One call every ten seconds and a burst of one: the second draw is refused however
    # long a store round trip takes.
    bulk = _key("bulk")
    search = replace(bulk, method_class="search")
    limit = Declared(0.1)
    answers = [
        await upstream_budget.acquire(bulk, 1, "live", principal="live:a", declared=limit)
        for _ in range(2)
    ]
    assert [type(a) for a in answers] == [Grant, Deny]
    assert isinstance(answers[1], Deny) and answers[1].reason == "rate_limited"
    got = await upstream_budget.acquire(search, 1, "live", principal="live:a", declared=limit)
    assert isinstance(got, Grant)
    by_class = {s.key.method_class: s for s in (await _state(bulk), await _state(search))}
    assert by_class["bulk"].declared_rps == 0.1 and by_class["search"].declared_rps == 0.1


async def test_pause_then_additive_recovery(
    store_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gcra, "AIMD_WINDOW_S", 2.0)
    key, limit = _key(), Declared(10.0)
    store = upstream_budget._store()
    state, now = await store.read(key)
    assert await store.write(key, state, replace(state, learned_rps=8.0), durable=True)
    await upstream_budget.report(key, 429, {"Retry-After": "3"}, declared=limit)
    paused = await _state(key)
    assert paused.learned_rps == 4.0 and paused.paused_until is not None
    until = paused.paused_until.timestamp()

    async def draw() -> Grant | Deny | None:
        try:
            return await upstream_budget.acquire(key, 1, "live", principal="live:a", declared=limit)
        except Unavailable:  # a store slower than its wait: this draw is refused
            return None

    refused: list[Deny] = []
    while time.time() < until - 0.2:
        got = await draw()
        assert not isinstance(got, Grant), "a draw was granted during the pause"
        if got is not None:
            refused.append(got)
        await asyncio.sleep(0.1)
    assert refused and {d.reason for d in refused} == {"paused"}
    await asyncio.sleep(max(0.0, until - time.time()) + 0.1)
    assert (await _state(key)).learned_rps == 4.0

    steps: list[tuple[float, float]] = []  # (store time, learned rate) at each change
    deadline = time.time() + 30.0
    while time.time() < deadline and len(steps) < 3:
        got = await draw()
        learned = (await _state(key)).learned_rps
        if isinstance(got, Grant) and (not steps or steps[-1][1] != learned):
            steps.append((got.at.timestamp(), learned or 10.0))
        await asyncio.sleep(0.25)
    assert [r for _, r in steps] == [5.0, 6.0, 7.0], steps
    gaps = [b - a for (a, _), (b, _) in zip(steps, steps[1:], strict=False)]
    assert all(g >= gcra.AIMD_WINDOW_S - 0.01 for g in gaps), steps


@pytest.mark.slow
async def test_two_classes_fair_share(store_env: dict[str, str]) -> None:
    # A KeeperMap grant is three Keeper round trips, and two writers of one key conflict
    # (docs/architecture/upstream-budgets.md), so its case shares a lower rate.
    rate = 10.0 if store_env["LOOM_STORAGE_AUTHORITY"] == "postgres" else 4.0
    key, limit = _key(), Declared(rate)
    grants: dict[str, list[float]] = {"live:a": [], "sync": []}
    end = time.time() + 120.0

    async def offer(principal: str, cls: Any) -> None:
        while time.time() < end:
            try:
                got = await upstream_budget.acquire(
                    key, 1, cls, principal=principal, declared=limit
                )
            except Unavailable:  # a store slower than its wait: this draw is refused
                got = None
            if isinstance(got, Grant):
                grants[principal].append(got.at.timestamp())
            await asyncio.sleep(1 / 30)

    await asyncio.gather(offer("live:a", "live"), offer("sync", "sync"))
    start = min(min(ts) for ts in grants.values())
    for window in range(2):
        lo, hi = start + 60 * window, start + 60 * (window + 1)
        counts = {p: sum(lo <= t < hi for t in ts) for p, ts in grants.items()}
        assert min(counts.values()) >= 0.95 * rate / 2 * 60, counts


@pytest.mark.slow
async def test_gcra_replay_holds(store_env: dict[str, str]) -> None:
    key, mode = _key(), store_env["LOOM_STORAGE_AUTHORITY"]
    parts = (key.org, key.credential_id, key.upstream, key.method_class)
    plan = FleetPlan(
        mode, parts, Declared(10.0), replicas=4, bots=4, bot_rps=8.0, native_sync=False, seconds=60
    )
    with UpstreamFake() as upstream:
        result = await asyncio.to_thread(run_fleet, plan, upstream, store_env)
    rate, burst = 10.0, 10
    for window_s in (1.0, 10.0, 60.0):
        assert result.most_in(window_s) <= rate * window_s + burst, (window_s, result.windows())
    assert result.grants and len(result.arrivals) == len(result.grants)

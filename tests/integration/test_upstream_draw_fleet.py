"""Processes whose calls take the clients' draw path share one upstream budget, as a
deployment's replicas do: each call draws first and reports its answer, a refusal is
waited out inside the draw, and together the processes draw the declared rate and never
pass it, on each store (server/clients/upstream_draw.py,
docs/architecture/upstream-budgets.md). The KeeperMap case runs in the ClickHouse
integration job alone, as `test_upstream_budget_stores.py`'s do."""

from __future__ import annotations

import asyncio

import pytest

from server.core.upstream_budget import Declared
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import FleetPlan, run_fleet
from tests.integration.test_upstream_budget_stores import store_env as store_env  # the fixture
from tests.integration.upstream_fake import UpstreamFake

pytestmark = pytest.mark.asyncio


@pytest.mark.slow
async def test_drawing_processes_share_the_declared_rate(store_env: dict[str, str]) -> None:
    rate, burst = 10.0, 10
    key = (unique_org("draws"), "source:fleet", "docs", "default")
    plan = FleetPlan(
        store_env["LOOM_STORAGE_AUTHORITY"],  # type: ignore[arg-type]
        key,
        Declared(rate),
        replicas=3,
        bots=3,
        bot_rps=8.0,
        seconds=30,
        via="draw",
    )
    with UpstreamFake() as upstream:
        result = await asyncio.to_thread(run_fleet, plan, upstream, store_env)
    for window_s in (1.0, 10.0, 30.0):
        assert result.most_in(window_s) <= rate * window_s + burst, (window_s, result.windows(1))
    # Every call drew first, and the fleet uses nearly the whole rate.
    assert len(result.arrivals) == len(result.grants)
    assert len(result.grants) >= 0.85 * rate * plan.seconds, result.windows(5.0)
    assert result.unavailable <= len(result.grants) // 100, result.unavailable
    # The sync loops drew beside the live ones.
    assert {a.principal for a in result.arrivals} >= {"sync", "live:bot0"}

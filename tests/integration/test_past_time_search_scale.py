"""A search at another time beside today's searches, over a namespace of
`LOOM_PAST_TIME_KEYS` keys (5,000 unless set), against the server and a ClickHouse the
run started.

Run it alone for figures: it measures latencies, so a neighbour on the same machine
moves them. It prints what it measured.

  LOOM_PAST_TIME_KEYS=250000 pytest tests/integration/test_past_time_search_scale.py -s
"""

from __future__ import annotations

import asyncio
import os
import random
import statistics
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

KEYS = int(os.environ.get("LOOM_PAST_TIME_KEYS") or 5_000)
# The most one search at another time may take while twenty run side by side.
BUDGET_S = float(os.environ.get("LOOM_PAST_TIME_SEARCH_BUDGET_S") or 10.0)
BATCH = 200
AGENT = "writer"
PLACES = ("Osaka", "Lisbon", "Berlin", "Madrid", "Dublin", "Lagos", "Quito", "Hanoi")
THINGS = ("runbook", "price list", "lease", "launch plan", "roster", "audit", "budget")
SYLLABLES = (
    "ka",
    "lo",
    "mi",
    "ren",
    "tu",
    "sha",
    "vor",
    "pel",
    "dan",
    "qui",
    "zor",
    "bex",
    "fim",
    "gul",
)


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-search-scale")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=300,
    ) as c:
        yield c


def _text(i: int) -> str:
    """A text unlike its neighbours, so the write path judges none a near duplicate of
    another, that still holds the words the two queries ask for."""
    rng = random.Random(i)
    words = " ".join("".join(rng.choice(SYLLABLES) for _ in range(3)) for _ in range(10))
    place, thing = PLACES[i % len(PLACES)], THINGS[i % len(THINGS)]
    return f"{words}: the {thing} of the {place} office, entry {i}"


async def _seed(client: httpx.AsyncClient, me: dict[str, str]) -> datetime:
    """Write `KEYS` keys through the wire, so each has its vector, and edit one in
    twenty after the instant returned: those are found by their words alone."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    for start in range(0, KEYS, BATCH):
        entries = [
            {"memory_key": f"k{i:07d}", "value": _text(i)}
            for i in range(start, min(start + BATCH, KEYS))
        ]
        r = await client.post("/v1/memory.bulk_set", json={**scope, "entries": entries})
        assert r.status_code == 200, r.text
    await asyncio.sleep(1)
    held = datetime.now(UTC)
    await asyncio.sleep(1)
    for start in range(0, KEYS, BATCH * 20):
        entries = [
            {"memory_key": f"k{i:07d}", "value": f"{_text(i)}, then revised"}
            for i in range(start, min(start + BATCH * 20, KEYS), 20)
        ]
        r = await client.post("/v1/memory.bulk_set", json={**scope, "entries": entries})
        assert r.status_code == 200, r.text
    return held


async def _timed(client: httpx.AsyncClient, body: dict[str, Any]) -> float:
    started = time.perf_counter()
    r = await client.post("/v1/memory.search", json=body)
    assert r.status_code == 200, r.text
    return time.perf_counter() - started


def _p95(samples: list[float]) -> float:
    return statistics.quantiles(samples, n=20)[-1]


async def test_past_time_searches_do_not_slow_present_ones(client, me) -> None:
    """Twenty searches at another time beside a load of today's searches: today's p95
    stays within 10% of its figure alone (and of 50 ms, the noise of a shared machine),
    and no search at another time takes longer than its budget."""
    held = await _seed(client, me)
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    today = {**scope, "query": "the lease of the Lisbon office", "auto_touch": False}
    then = {**scope, "query": "the runbook of the Osaka office", "known_as_of": held.isoformat()}

    first = await client.post("/v1/memory.search", json=then)
    assert first.status_code == 200, first.text
    out = first.json()
    assert out["results"] and out["coverage"]["namespace"] == me["namespace"]
    assert {h["matched_on"] for h in out["results"]} <= {"vector", "words"}

    for _ in range(5):  # warm both paths before either is measured
        await _timed(client, today)
        await _timed(client, then)
    alone = [await _timed(client, today) for _ in range(40)]
    then_alone = [await _timed(client, then) for _ in range(20)]

    async def present_load() -> list[float]:
        return [await _timed(client, today) for _ in range(40)]

    async def past_load() -> list[float]:
        return list(await asyncio.gather(*(_timed(client, then) for _ in range(20))))

    beside, past = await asyncio.gather(present_load(), past_load())
    figures = {
        "keys": KEYS,
        "today_alone_p50_ms": round(statistics.median(alone) * 1000, 1),
        "today_alone_p95_ms": round(_p95(alone) * 1000, 1),
        "today_beside_p95_ms": round(_p95(beside) * 1000, 1),
        "then_alone_p50_ms": round(statistics.median(then_alone) * 1000, 1),
        "then_alone_p95_ms": round(_p95(then_alone) * 1000, 1),
        "then_20_concurrent_max_ms": round(max(past) * 1000, 1),
    }
    print(f"\npast-time search scale: {figures}")
    assert max(past) <= BUDGET_S, figures
    assert _p95(beside) <= max(_p95(alone) * 1.10, _p95(alone) + 0.050), figures

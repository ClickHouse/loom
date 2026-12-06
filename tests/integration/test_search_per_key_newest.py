"""memory.search through the server: a key ten sessions wrote is served as three rows,
its newest among them, and the other seven on later pages.

The values are built for the checkout's fake embedder, which scores shared character
trigrams: each later day's value carries more words the query lacks, so days 1, 2 and 3
rank first and day 10 last, and rank alone never reaches the newest. The key shares no
word with the query, so no row ranks by its key.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

KEY = "site_alpha"
QUERY = "which city is the team office in"
CITIES = ["Lisbon", "Oslo", "Turin", "Ghent", "Malmo", "Split", "Tartu", "Porto", "Basel", "Cork"]
FILLER = (
    "ledger harbor violet quartz meadow copper lantern thistle marble saffron "
    "walnut ribbon glacier pepper anchor bramble cobalt dune ember fjord"
).split()


def _value(day: int) -> str:
    """Day 1 is the sentence alone; each later day adds two words the query lacks."""
    tail = " ".join(FILLER[: 2 * (day - 1)])
    return f"The team office is in the city of {CITIES[day - 1]}. {tail}".strip()


def _sessions(hits: list[dict[str, Any]]) -> list[str]:
    return [h["session_id"] for h in hits if h["memory_key"] == KEY]


@pytest.mark.asyncio
async def test_ten_sessions_of_one_key_serve_the_newest_row(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    from tests.integration._eventually import eventually
    from tests.integration._resources import unique_org

    org, ns = unique_org("per-key-newest"), f"newest-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"])
    async with Agent(
        org=org, namespace=ns, agent="bot", base_url=control_plane_url, api_key=tok
    ) as a:
        for day in range(1, 11):
            await a.call(
                "memory.set",
                {
                    "memory_key": KEY,
                    "value": _value(day),
                    "session_id": f"s{day:02d}",
                    "valid_at": f"2025-03-{day:02d}T09:00:00Z",
                },
            )
        await a.call(
            "memory.set", {"memory_key": "standup_time", "value": "The team standup is at ten."}
        )

        first = await a.call("memory.search", {"query": QUERY, "top_k": 5, "paging": True})
        block = [h for h in first["results"] if h["memory_key"] == KEY]
        # The cap's two best-ranked rows, then the newest in the third's seat, ahead of
        # the other key.
        assert _sessions(first["results"]) == ["s01", "s02", "s10"], first["results"]
        assert block[2]["valid_at"].startswith("2025-03-10"), block[2]
        assert first["results"][-1]["memory_key"] == "standup_time"
        assert first["candidates_total"] == 11 and first["next_page"], first

        async def read_page(handle: str) -> dict[str, Any] | None:
            # The page is parked by an unwaited insert: a read ahead of its flush finds none.
            served = await a.call("memory.search", {"query": QUERY, "top_k": 5, "page": handle})
            return served if served["results"] else None

        later: list[dict[str, Any]] = []
        page = first["next_page"]
        while page:
            served = await eventually(lambda h=page: read_page(h), description=f"page {page}")
            later.extend(served["results"])
            page = served.get("next_page")
        # The displaced third-ranked row and the six below it.
        assert sorted(_sessions(later)) == [f"s{day:02d}" for day in range(3, 10)], later
        # Rank alone would not have served the newest row: every row on a later page
        # outranks it.
        assert all(h["rank_score"] > block[2]["rank_score"] for h in later), (block[2], later)

"""Ranking by use on the stores under test, under either authority: a memory shown fifty
times and used by nobody is ahead of one used once until the fold counts both again, and
behind it after, in `memory.search`, the stack's recent section and `memory.list` by score.
A pin then takes the boost of its use away."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity

pytestmark = pytest.mark.asyncio

SHOWN, USED = "runbook/shown", "runbook/used"


async def _fold_everything(org: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fold's first pass once every replica runs this build, held to the test's org."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import org_registry, pg
    from server.core.ch import get_client
    from server.memory.workers import usage_fold
    from server.workers import pass_context

    async def ready(_ch: Any, _migration: int) -> bool:
        return True

    async def no_acted(_ch: Any, _result: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(org_registry, "takes_work", lambda o, refused: o == org)
    monkeypatch.setattr(usage_fold, "fleet_at", ready)
    monkeypatch.setattr(usage_fold, "acted_pass", no_acted)
    usage_fold.reset_watermark()
    ch = get_client()
    await ch.connect()
    pass_context.begin("usage_fold")
    try:
        await usage_fold.run_pass(ch=ch)
    finally:
        pass_context.clear()
        usage_fold.reset_watermark()
        await ch.disconnect()
        if pg.enabled():
            await pg.close_pool()


async def test_a_memory_used_once_ranks_above_one_shown_fifty_times(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    who = minted_identity(mint_test_token, "rank-by-use")
    org, ns = who["org"], who["namespace"]
    base = {"org": org, "namespace": ns, "agent": "a"}
    bearer = {"Authorization": f"Bearer {who['token']}"}
    async with httpx.AsyncClient(base_url=control_plane_url, headers=bearer, timeout=60) as c:

        async def call(op: str, **fields: Any) -> dict[str, Any]:
            r = await c.post(f"/v1/{op}", json=base | fields)
            assert r.status_code == 200, r.text
            return r.json()

        async def search() -> list[dict[str, Any]]:
            found = await call(
                "memory.search",
                query="when does the deploy window open",
                search_mode="bm25_hybrid",
                auto_touch=False,
                explain=True,
            )
            return found["results"]

        async def orders() -> dict[str, list[str]]:
            stack = await call("memory.stack")
            listed = await call("memory.list", sort_by="score")
            return {
                "search": [h["memory_key"] for h in await search()],
                "stack": [
                    e["memory_key"] for e in stack["entries"] if e["section"] == "recent_recall"
                ],
                "list": [e["memory_key"] for e in listed["entries"]],
            }

        ids = {}
        rows = {
            key: {
                "memory_key": key,
                "value": f"The deploy window for region {day} opens at nine",
                "memory_type": "semantic",
            }
            for key, day in ((USED, "Tuesday"), (SHOWN, "Monday"))
        }
        for key, row in rows.items():
            ids[key] = uuid.UUID((await call("memory.set", **row))["memory_id"])
            await asyncio.sleep(1.1)  # the stack and the list order by whole seconds
        ch_client.insert(
            "loom.memory_usage_events",
            [[ids[SHOWN], org, ns, "recall", 50], [ids[USED], org, ns, "used", 1]],
            column_names=["memory_id", "org", "namespace", "event_type", "event_count"],
        )
        # The fifty recalls as a build that counted them folded them, copied into the
        # memory's own folded row.
        ch_client.insert(
            "loom.memory_folds",
            [[org, ns, "a", "-", SHOWN, ids[SHOWN], 51, datetime.now(UTC), 1]],
            column_names=[
                "org",
                "namespace",
                "agent",
                "user_id",
                "memory_key",
                "memory_id",
                "reinforcement_count",
                "last_reinforced_at",
                "version",
            ],
        )

        async def both_served() -> dict[str, list[str]] | None:
            seen = await orders()
            return seen if all(len(keys) == 2 for keys in seen.values()) else None

        before = await eventually(both_served, description="both memories in every read")
        assert before == dict.fromkeys(("search", "stack", "list"), [SHOWN, USED])

        await _fold_everything(org, monkeypatch)
        assert await orders() == dict.fromkeys(("search", "stack", "list"), [USED, SHOWN])
        # The recalls are still counted and served.
        listed = await call("memory.list", sort_by="score")
        assert [e["recall_count"] for e in listed["entries"]] == [0, 50]

        async def boost_of_used() -> float | None:
            (hit,) = (h for h in await search() if h["memory_key"] == USED)
            return hit["score_components"].get("reinforcement")

        assert (await boost_of_used() or 0.0) > 0.0
        await call("memory.pin", **rows[USED])

        async def unboosted() -> bool:
            return await boost_of_used() is None

        await eventually(unboosted, description="the pinned memory without a boost")

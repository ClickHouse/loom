"""The label upkeep pass's count of the labelled outputs waiting for review
(`label_upkeep.backlog_pass`): every org whose namespaces ask for review is counted and
the oldest item's age published; an org whose backlog cannot be read is left out; a pass
short of time before the last org publishes nothing and leaves the orgs to the next pass,
a stopped pass stops the count, and the count runs before the recount, so a long recount
never leaves it out."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.memory.workers import label_upkeep
from server.workers import pass_context

pytestmark = pytest.mark.asyncio


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Three orgs that ask for review, each one's backlog (or the error its read raises),
    the gauges published and the orgs read."""
    state: dict[str, Any] = {"backlog": {}, "published": [], "read": []}

    async def review_orgs() -> list[str]:
        return ["acme", "globex", "initech"]

    async def backlog(org: str) -> Any:
        state["read"].append(org)
        found = state["backlog"].get(org, (0, None))
        if isinstance(found, Exception):
            raise found
        return found

    def publish(items: int, oldest_s: float) -> None:
        state["published"].append((items, oldest_s))

    monkeypatch.setattr(label_upkeep.declassify, "review_orgs", review_orgs)
    monkeypatch.setattr(label_upkeep.labelled_list, "backlog", backlog)
    monkeypatch.setattr(label_upkeep.metrics_gauges, "set_labelled_backlog", publish)
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: 3600.0)
    return state


async def test_every_org_is_counted_and_the_oldest_published(world: dict[str, Any]) -> None:
    now = naive_utc_now()
    world["backlog"] = {
        "acme": (2, now - timedelta(hours=2)),
        "globex": (3, now - timedelta(hours=1)),
        "initech": RuntimeError("down"),
    }
    assert await label_upkeep.backlog_pass() == (5, False)
    ((items, oldest_s),) = world["published"]
    assert items == 5 and 7_190 < oldest_s < 7_300


async def test_a_pass_short_of_time_publishes_nothing_and_leaves_the_rest(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    room = iter([3600.0, 1.0])
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: next(room))
    world["backlog"] = {"acme": (2, naive_utc_now())}
    # The figures of a part of the orgs would read as a smaller backlog.
    assert await label_upkeep.backlog_pass() == (2, True)
    assert (world["read"], world["published"]) == (["acme"], [])


async def test_a_stopped_pass_stops_the_count(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped() -> None:
        raise pass_context.PassStopped

    monkeypatch.setattr(label_upkeep.pass_context, "check_stop", stopped)
    with pytest.raises(pass_context.PassStopped):
        await label_upkeep.backlog_pass()
    assert (world["read"], world["published"]) == ([], [])


async def test_the_backlog_is_counted_before_the_recount(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def backlog_pass() -> tuple[int, bool]:
        order.append("backlog")
        return 4, False

    async def recount() -> dict[str, Any]:
        order.append("recount")
        return {"orgs": 1, "entries": 0}

    monkeypatch.setattr(label_upkeep, "backlog_pass", backlog_pass)
    monkeypatch.setattr(label_upkeep, "_pass", recount)
    done = await label_upkeep.run_pass()
    assert (order, done["awaiting_review"]) == (["backlog", "recount"], 4)

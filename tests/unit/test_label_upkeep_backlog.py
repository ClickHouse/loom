"""The label upkeep pass's count of the labelled outputs waiting for review
(`label_upkeep.backlog_pass`): every org whose namespaces ask for review is counted and
the oldest item's age published once the whole sweep of the orgs is counted; an org whose
backlog read fails is read once more while the count has room, and one still not counted
is a failed leg of the pass and ends its sweep unpublished, the next pass starting a new
one; the count takes at most half of the pass's time, and a sweep it does not finish
publishes nothing and goes on in the next pass after the last org counted; a sweep left
for over an hour starts again;
a stopped pass stops the count, and the count runs before the recount, whose outcome
records the backlog of a whole sweep alone."""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.memory.workers import label_upkeep
from server.workers import pass_context

pytestmark = pytest.mark.asyncio


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Three orgs that ask for review, each one's backlog (or the error its read raises, or
    a list of either, one a read), the gauges published and the orgs read."""
    state: dict[str, Any] = {"backlog": {}, "published": [], "read": []}

    async def review_orgs() -> list[str]:
        return ["acme", "globex", "initech"]

    async def backlog(org: str) -> Any:
        state["read"].append(org)
        found = state["backlog"].get(org, (0, None))
        if isinstance(found, list):
            found = found.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    def publish(items: int, oldest_s: float) -> None:
        state["published"].append((items, oldest_s))

    def note_failure(exc: BaseException, what: str = "") -> None:
        state["failed"].append((type(exc).__name__, what))

    state["failed"] = []
    monkeypatch.setattr(label_upkeep.declassify, "review_orgs", review_orgs)
    monkeypatch.setattr(label_upkeep.labelled_list, "backlog", backlog)
    monkeypatch.setattr(label_upkeep.metrics_gauges, "set_labelled_backlog", publish)
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: 3600.0)
    monkeypatch.setattr(label_upkeep.pass_context, "note_failure", note_failure)
    monkeypatch.setattr(label_upkeep, "_sweep", label_upkeep._Sweep())
    return state


def _room(monkeypatch: pytest.MonkeyPatch, *seconds: float) -> None:
    """The pass's time left at each read: the first at the count's start, then one per org."""
    room = iter(seconds)
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: next(room))


async def test_every_org_is_counted_and_the_oldest_published(world: dict[str, Any]) -> None:
    now = naive_utc_now()
    world["backlog"] = {
        "acme": (2, now - timedelta(hours=2)),
        "globex": (3, now - timedelta(hours=1)),
    }
    assert await label_upkeep.backlog_pass() == (5, False)
    ((items, oldest_s),) = world["published"]
    assert items == 5 and 7_190 < oldest_s < 7_300
    assert world["failed"] == []


async def test_an_org_read_again_after_a_failure_is_counted(world: dict[str, Any]) -> None:
    now = naive_utc_now()
    world["backlog"] = {"acme": (2, now), "initech": [RuntimeError("blip"), (3, now)]}
    assert await label_upkeep.backlog_pass() == (5, False)
    assert (world["read"], world["failed"]) == (["acme", "globex", "initech", "initech"], [])


async def test_an_org_not_counted_is_a_failed_leg_and_publishes_no_sweep(
    world: dict[str, Any],
) -> None:
    """A sweep without the org would read as a smaller backlog: the gauges keep the last
    whole sweep's figures, and the failure shows in the worker's failures on every pass
    that reads the org."""
    world["backlog"] = {"acme": (2, naive_utc_now()), "initech": RuntimeError("down")}
    for _ in range(2):
        assert await label_upkeep.backlog_pass() == (None, False)
    assert (world["published"], world["read"].count("initech")) == ([], 4)
    assert world["failed"] == [("RuntimeError", "labelled backlog")] * 2
    # The next sweep counts every org again.
    world["backlog"]["initech"] = (1, None)
    assert await label_upkeep.backlog_pass() == (3, False)


async def test_an_org_not_counted_ends_the_sweep_and_the_next_pass_starts_anew(
    world: dict[str, Any],
) -> None:
    """The orgs after it are not counted for a sweep that cannot publish; the next pass
    reads every org from the first."""
    now = naive_utc_now()
    down = RuntimeError("down")
    world["backlog"] = {"acme": (2, now), "globex": [down, down, (3, now)]}
    assert await label_upkeep.backlog_pass() == (None, False)
    assert (world["read"], world["published"]) == (["acme", "globex", "globex"], [])
    assert await label_upkeep.backlog_pass() == (5, False)
    assert world["read"][3:] == ["acme", "globex", "initech"]


async def test_a_failed_org_is_not_read_again_past_the_counts_share(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 300 s left at its start, the count reads no org once 180 s are left: the retry
    neither."""
    _room(monkeypatch, 300.0, 290.0, 170.0)
    world["backlog"] = {"acme": RuntimeError("down")}
    assert await label_upkeep.backlog_pass() == (None, False)
    assert (world["read"], world["failed"]) == (["acme"], [("RuntimeError", "labelled backlog")])


async def test_a_pass_short_of_time_publishes_nothing_and_leaves_the_rest(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _room(monkeypatch, 3600.0, 3600.0, 1.0)
    world["backlog"] = {"acme": (2, naive_utc_now())}
    # The figures of a part of the orgs would read as a smaller backlog.
    assert await label_upkeep.backlog_pass() == (None, True)
    assert (world["read"], world["published"]) == (["acme"], [])


async def test_the_next_pass_goes_on_after_the_last_org_counted(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = naive_utc_now()
    world["backlog"] = {
        "acme": (2, now - timedelta(hours=2)),
        "globex": (3, now - timedelta(hours=1)),
    }
    _room(monkeypatch, 3600.0, 3600.0, 1.0)
    assert await label_upkeep.backlog_pass() == (None, True)
    monkeypatch.setattr(label_upkeep.pass_context, "time_left", lambda: 3600.0)
    assert await label_upkeep.backlog_pass() == (5, False)
    assert world["read"] == ["acme", "globex", "initech"]
    ((items, oldest_s),) = world["published"]
    assert items == 5 and 7_190 < oldest_s < 7_300
    # The sweep is whole: the next pass counts every org again.
    assert await label_upkeep.backlog_pass() == (5, False)
    assert world["read"][3:] == ["acme", "globex", "initech"]


async def test_the_count_leaves_the_recount_half_of_the_pass(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With 300 s left at its start, the count starts no org once 180 s are left: half the
    pass, and one org's room."""
    _room(monkeypatch, 300.0, 290.0, 200.0, 170.0)
    assert await label_upkeep.backlog_pass() == (None, True)
    assert (world["read"], world["published"]) == (["acme", "globex"], [])


async def test_a_sweep_left_for_over_an_hour_starts_again(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = label_upkeep._Sweep(began=time.monotonic() - 7_200, last="acme", items=9)
    monkeypatch.setattr(label_upkeep, "_sweep", stale)
    world["backlog"] = {"acme": (2, naive_utc_now())}
    assert await label_upkeep.backlog_pass() == (2, False)
    assert world["read"] == ["acme", "globex", "initech"]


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

    async def backlog_pass() -> tuple[int | None, bool]:
        order.append("backlog")
        return 4, False

    async def recount() -> dict[str, Any]:
        order.append("recount")
        return {"orgs": 1, "entries": 0}

    monkeypatch.setattr(label_upkeep, "backlog_pass", backlog_pass)
    monkeypatch.setattr(label_upkeep, "_pass", recount)
    done = await label_upkeep.run_pass()
    assert (order, done["awaiting_review"]) == (["backlog", "recount"], 4)


@pytest.mark.parametrize("unfinished", [(None, True), (None, False)])
async def test_a_pass_that_published_no_sweep_records_no_backlog(
    monkeypatch: pytest.MonkeyPatch, unfinished: tuple[None, bool]
) -> None:
    """The items of a part of the orgs, or of none when the orgs could not be read, are no
    backlog."""

    async def backlog_pass() -> tuple[int | None, bool]:
        return unfinished

    async def recount() -> dict[str, Any]:
        return {"orgs": 1, "entries": 0}

    monkeypatch.setattr(label_upkeep, "backlog_pass", backlog_pass)
    monkeypatch.setattr(label_upkeep, "_pass", recount)
    assert "awaiting_review" not in await label_upkeep.run_pass()


async def test_orgs_that_cannot_be_read_publish_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def review_orgs() -> list[str]:
        raise RuntimeError("down")

    monkeypatch.setattr(label_upkeep.declassify, "review_orgs", review_orgs)
    assert await label_upkeep.backlog_pass() == (None, False)
    assert world["published"] == []

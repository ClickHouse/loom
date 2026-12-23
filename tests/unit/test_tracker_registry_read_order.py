"""The tracker source registry installs its reads in the order they started
(`registry_sources._read`): a plain read still in flight when a forced one starts lands
before it, never over it. A read that waited runs no statement when the wait left the
snapshot it wanted, says so when no read landed, and has one deadline for its wait and
its statement."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.core import ch
from server.observability import degradations
from server.tracker.app import registry_sources
from server.tracker.domain import sources
from tests.unit.clock_fake import ManualClock, idle_time

_DID_NOT_LAND = "tracker: sources_registry_unread (the read in flight did not land)"


def _row(host: str) -> dict[str, Any]:
    return {"org": "acme", "name": "issues", "host": host, "database": "qa", "user": "reader"}


def _hosts(snapshot: list[sources.DbSource]) -> list[str]:
    return [source.host for source in snapshot]


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(registry_sources.settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources.settings, "tracker_sources_refresh_seconds", 60.0)
    registry_sources.reset_for_tests()
    yield
    registry_sources.reset_for_tests()


def _read(*, force: bool = False) -> asyncio.Task[list[sources.DbSource]]:
    return asyncio.create_task(registry_sources.refresh_db_sources(force=force, ch=object()))


async def _request(*, force: bool = False) -> tuple[list[str], list[str]]:
    """One request's read: the hosts it answers with and the notes it lists."""
    degradations.begin()
    answer = await registry_sources.refresh_db_sources(force=force, ch=object())
    return _hosts(answer), degradations.current()


async def _queued(*tasks: asyncio.Task[Any]) -> None:
    """Let `tasks` run to their wait for the read in flight."""
    for _ in range(3):
        await asyncio.sleep(0)
    assert not any(task.done() for task in tasks)


class _Registry:
    """A registry whose first statement answers when the test says, with the rows of
    before a write; each later one answers at once with the rows of after it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[str] = []
        self.began = asyncio.Event()
        self.answer = asyncio.Event()
        monkeypatch.setattr(registry_sources, "_read_rows", self._rows)

    async def _rows(self, _client: object) -> list[dict[str, Any]]:
        if not self.asked:
            self.asked.append("before the write")
            self.began.set()
            await self.answer.wait()
            return [_row("old.example")]
        self.asked.append("after the write")
        return [_row("new.example")]

    async def in_flight(self, *, force: bool = False) -> asyncio.Task[list[sources.DbSource]]:
        """A read whose statement has begun and has not answered."""
        read = _read(force=force)
        await self.began.wait()
        assert not read.done()
        return read


async def _a_forced_read_follows_a_read_in_flight(
    monkeypatch: pytest.MonkeyPatch, *, first_forced: bool = False
) -> list[str]:
    """A read whose statement answers late with the rows of before a write, and a forced
    read started after it that reads the rows of after: what the statements were asked
    for, in order, once both ended."""
    registry = _Registry(monkeypatch)
    first = await registry.in_flight(force=first_forced)
    forced = _read(force=True)
    await _queued(forced)
    assert registry.asked == ["before the write"]
    registry.answer.set()
    assert _hosts(await forced) == ["new.example"]
    await first
    return registry.asked


async def test_a_plain_read_in_flight_never_lands_over_the_forced_read_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rows a plain read took before a write are installed over those of
    the forced read that followed the write."""
    asked = await _a_forced_read_follows_a_read_in_flight(monkeypatch)
    assert asked == ["before the write", "after the write"]
    assert _hosts(sources.registered()) == ["new.example"]
    # The snapshot is the forced read's, so a plain refresh finds it fresh.
    assert _hosts(await registry_sources.refresh_db_sources(ch=object())) == ["new.example"]
    assert len(asked) == 2


async def test_a_forced_read_reads_again_after_a_forced_read_that_began_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a forced read takes the rows of a forced read whose statement began
    before it asked: the write it follows can be newer than that statement."""
    asked = await _a_forced_read_follows_a_read_in_flight(monkeypatch, first_forced=True)
    assert asked == ["before the write", "after the write"]
    assert _hosts(sources.registered()) == ["new.example"]


async def test_forced_reads_that_asked_during_one_read_share_the_statement_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when each forced read that waited runs a statement of its own in turn. The
    first of them began after every one of them asked, so its rows are the rows each
    wanted, and a plain read behind them takes those too."""
    registry = _Registry(monkeypatch)
    first = await registry.in_flight()
    forced = [_read(force=True) for _ in range(3)]
    plain = _read()
    await _queued(*forced, plain)
    registry.answer.set()
    for read in (*forced, plain):
        assert _hosts(await read) == ["new.example"]
    await first
    assert registry.asked == ["before the write", "after the write"]


async def test_a_plain_read_that_finds_a_read_in_flight_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = _Registry(monkeypatch)
    first = await registry.in_flight()
    others = [asyncio.create_task(_request()) for _ in range(3)]
    await _queued(*others)
    registry.answer.set()
    assert _hosts(await first) == ["old.example"]
    for read in others:
        assert await read == (["old.example"], [])
    assert registry.asked == ["before the write"]


async def test_a_request_cut_while_it_waits_leaves_the_turn_to_the_read_behind_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request cut during its wait for the read in flight takes the turn,
    or keeps the read behind it waiting."""
    registry = _Registry(monkeypatch)
    first = await registry.in_flight()
    cut, forced = _read(), _read(force=True)
    await _queued(cut, forced)
    cut.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cut
    registry.answer.set()
    assert _hosts(await forced) == ["new.example"]
    assert _hosts(await first) == ["old.example"]
    assert registry.asked == ["before the write", "after the write"]


async def _a_read_that_does_not_land(
    monkeypatch: pytest.MonkeyPatch,
    end: Callable[[asyncio.Task[Any], asyncio.Event], Awaitable[None]],
) -> None:
    """Three requests wait on a read that `end` keeps from landing: each answers from the
    last snapshot and says so, none runs a statement, and the next request reads."""
    began, fails = asyncio.Event(), asyncio.Event()
    statements = 0

    async def rows(_client: object) -> list[dict[str, Any]]:
        nonlocal statements
        statements += 1
        began.set()
        await fails.wait()
        raise RuntimeError("the registry cannot be read")

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    first = _read()
    await began.wait()
    others = [asyncio.create_task(_request()) for _ in range(3)]
    await _queued(*others)
    await end(first, fails)
    for read in others:
        assert await read == ([], [_DID_NOT_LAND])
    assert statements == 1
    assert not registry_sources.loaded()

    async def one_row(_client: object) -> list[dict[str, Any]]:
        return [_row("one.example")]

    monkeypatch.setattr(registry_sources, "_read_rows", one_row)
    assert await _request() == (["one.example"], [])


async def test_plain_reads_that_waited_on_a_failed_read_say_so_and_do_not_each_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry that cannot be read costs the requests that arrive during one read one
    statement's wait, not one each in turn, and none of them presents the last snapshot
    as a whole answer."""

    async def fail(first: asyncio.Task[Any], fails: asyncio.Event) -> None:
        fails.set()
        assert await first == []

    await _a_read_that_does_not_land(monkeypatch, fail)


async def test_plain_reads_that_waited_on_a_read_cut_with_its_request_say_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request cut while its read is in flight keeps the turn, or when the
    requests that waited on it answer as from a read that landed."""

    async def cut(first: asyncio.Task[Any], fails: asyncio.Event) -> None:
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        # A statement one of the waiting requests began would wait for ever.
        fails.set()

    await _a_read_that_does_not_land(monkeypatch, cut)


async def test_a_read_has_one_deadline_for_its_wait_and_its_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that waited four of its ten seconds runs its statement with ten
    more, or when one whose wait takes all ten waits on."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(registry_sources, "time", clock)
    began = asyncio.Event()
    deadlines: list[float] = []

    async def rows(_client: object) -> list[dict[str, Any]]:
        deadlines.append(ch.class_timeout_s("read"))
        if len(deadlines) == 1:
            began.set()
            await asyncio.sleep(4)
            return [_row("old.example")]
        await asyncio.sleep(60)
        return [_row("new.example")]

    async def within(seconds: float) -> tuple[list[str], list[str]]:
        with ch.statement_timeout(seconds):
            return await _request(force=True)

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    with idle_time(asyncio.get_running_loop(), clock):
        first = _read()
        await began.wait()
        second, third = asyncio.create_task(within(10)), asyncio.create_task(within(10))
        await _queued(second, third)
        # The third read waits behind the second's statement until its own ten seconds
        # are gone: it runs no statement, keeps the snapshot and says so.
        assert await third == (
            ["old.example"],
            ["tracker: sources_registry_unread (TimeoutError)"],
        )
        assert clock.monotonic() == 1010.0
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
    assert deadlines[1:] == [6.0]


def test_each_event_loop_orders_its_own_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock binds to the loop its first waiter ran on: a second loop's reads take a lock
    of their own, as the CLI's and a test's loops need."""
    for _ in range(2):
        # The snapshot alone is emptied: the second loop meets what the first one left.
        sources.set_registered([])
        monkeypatch.setattr(registry_sources, "_LOADED_AT", 0.0)
        asked = asyncio.run(_a_forced_read_follows_a_read_in_flight(monkeypatch))
        assert asked == ["before the write", "after the write"]
        assert _hosts(sources.registered()) == ["new.example"]

"""The tracker source registry installs its reads in the order they started
(`registry_sources._read`): a plain read still in flight when a forced one starts lands
before it, never over it. A read that waited runs no statement when the wait left the
snapshot it wanted, reads when it did not, and has one deadline for its wait and its
statement."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from typing import Any

import pytest

from server.core import ch
from server.observability import degradations
from server.settings import settings
from server.tracker.app import registry_sources
from server.tracker.domain import sources
from tests.unit.clock_fake import ManualClock, idle_time

_UNREAD = "tracker: sources_registry_unread (RuntimeError)"


def _row(host: str) -> dict[str, Any]:
    return {"org": "acme", "name": "issues", "host": host, "database": "qa", "user": "reader"}


def _hosts(snapshot: list[sources.DbSource]) -> list[str]:
    return [source.host for source in snapshot]


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(settings, "tracker_sources_refresh_seconds", 60.0)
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


async def _settle() -> None:
    """Let the reads just started run until each waits or ends."""
    for _ in range(3):
        await asyncio.sleep(0)


async def _queued(*tasks: asyncio.Task[Any]) -> None:
    """Let `tasks` run to their wait for the read in flight."""
    await _settle()
    assert not any(task.done() for task in tasks)


async def _ended[T](task: asyncio.Task[T]) -> T:
    """What `task` answered. A read that still waits fails the case: no statement here
    waits on anything, so a read that has its turn ends within a few turns of the loop."""
    for _ in range(50):
        if task.done():
            break
        await asyncio.sleep(0)
    assert task.done(), "the read still waits for its turn"
    return task.result()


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
    await _settle()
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
    """Fails when each plain read that waited for a read that landed runs a statement of
    its own."""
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
    assert _hosts(await _ended(forced)) == ["new.example"]
    assert _hosts(await first) == ["old.example"]
    assert registry.asked == ["before the write", "after the write"]


async def test_the_read_behind_a_read_cut_with_its_request_reads_for_those_that_waited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request cut while its read is in flight keeps the turn, or when the
    requests that waited on it answer from the last snapshot instead of reading."""
    registry = _Registry(monkeypatch)
    first = await registry.in_flight()
    others = [asyncio.create_task(_request()) for _ in range(3)]
    await _queued(*others)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    for read in others:
        assert await _ended(read) == (["new.example"], [])
    assert registry.asked == ["before the write", "after the write"]


async def test_reads_behind_a_failed_read_each_read_in_turn_and_say_when_theirs_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request that waited on a read that failed presents the last snapshot
    as a whole answer, or when the requests read a registry that fails all at once."""
    began, fails = asyncio.Event(), asyncio.Event()
    statements = running = most = 0

    async def rows(_client: object) -> list[dict[str, Any]]:
        nonlocal statements, running, most
        statements, running = statements + 1, running + 1
        most = max(most, running)
        try:
            began.set()
            await fails.wait()
            raise RuntimeError("the registry cannot be read")
        finally:
            running -= 1

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    first = asyncio.create_task(_request())
    await began.wait()
    others = [asyncio.create_task(_request()) for _ in range(3)]
    await _queued(*others)
    fails.set()
    for read in (first, *others):
        assert await read == ([], [_UNREAD])
    assert (statements, most) == (4, 1)
    assert not registry_sources.loaded()


class _Replicas:
    """A registry whose first statement fails when the test says. After it a plain read
    lands on a replica that lags and answers with the rows of before a write; a forced
    one is answered with the rows of after it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked: list[str] = []
        self.began = asyncio.Event()
        self.fails = asyncio.Event()
        monkeypatch.setattr(registry_sources, "_read_rows", self._rows)

    async def _rows(self, replica: object) -> list[dict[str, Any]]:
        self.asked.append(str(replica))
        if len(self.asked) == 1:
            self.began.set()
            await self.fails.wait()
            raise RuntimeError("the registry cannot be read")
        return [_row("old.example" if replica == "lags" else "new.example")]

    def read(self, *, force: bool = False) -> asyncio.Task[list[sources.DbSource]]:
        replica = "current" if force else "lags"
        return asyncio.create_task(registry_sources.refresh_db_sources(force=force, ch=replica))

    async def in_flight(self) -> asyncio.Task[list[sources.DbSource]]:
        """A plain read whose statement has begun and has not failed yet."""
        read = self.read()
        await self.began.wait()
        return read


async def test_a_forced_read_takes_no_rows_of_a_plain_read_that_began_after_it_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a forced read takes the rows of the plain read that ran before it: a
    statement that began after the write can still be answered by a replica that lags."""
    replicas = _Replicas(monkeypatch)
    first = await replicas.in_flight()
    plain, forced = replicas.read(), replicas.read(force=True)
    await _queued(plain, forced)
    replicas.fails.set()
    assert await first == []
    assert _hosts(await plain) == ["old.example"]
    assert _hosts(await forced) == ["new.example"]
    assert replicas.asked == ["lags", "lags", "current"]
    assert _hosts(sources.registered()) == ["new.example"]


async def test_a_plain_read_that_asks_as_the_turn_changes_hands_reads_nothing_over_a_forced_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plain read that asks between one read's end and the next one's start
    installs the rows of a replica that lags over the forced read's, which the forced
    read behind it then takes for rows read after its own write."""
    replicas = _Replicas(monkeypatch)
    first = await replicas.in_flight()
    queued = replicas.read(force=True)
    await _queued(queued)
    # The failing read ends, and both of these ask before the queued read starts.
    replicas.fails.set()
    plain, forced = replicas.read(), replicas.read(force=True)
    assert _hosts(await forced) == ["new.example"]
    assert _hosts(await plain) == ["new.example"]
    assert await first == []
    assert _hosts(await queued) == ["new.example"]
    assert replicas.asked == ["lags", "current"]
    assert _hosts(sources.registered()) == ["new.example"]


async def test_a_read_has_one_deadline_for_its_wait_and_its_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that waited four of its ten seconds runs its statement with ten
    more, or when one whose wait takes all ten waits on. What is left is sent in whole
    milliseconds, rounded up."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(registry_sources, "time", clock)
    began = asyncio.Event()
    deadlines: list[float] = []

    async def rows(_client: object) -> list[dict[str, Any]]:
        deadlines.append(ch.class_timeout_s("read"))
        if len(deadlines) == 1:
            began.set()
            await asyncio.sleep(3.9996)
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
    assert deadlines[1:] == [6.001]


async def _a_reads_statement_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The time each statement had: a read's, and that of the forced read that waited
    for it no time at all."""
    times: list[float] = []
    registry = _Registry(monkeypatch)
    monkeypatch.setattr(registry_sources, "time", ManualClock(t=1000.0))

    async def rows(client: object) -> list[dict[str, Any]]:
        times.append(ch.class_timeout_s("read"))
        return await registry._rows(client)

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    first = await registry.in_flight()
    forced = _read(force=True)
    await _queued(forced)
    registry.answer.set()
    assert _hosts(await forced) == ["new.example"]
    await first
    assert registry.asked == ["before the write", "after the write"]
    return times


async def test_reads_with_no_statement_deadline_wait_their_turn_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a deployment that turned the read deadline off has its registry reads
    refused, bounded or run out of order."""
    monkeypatch.setattr(settings, "ch_timeout_read_s", 0.0)
    assert await _a_reads_statement_time(monkeypatch) == [0.0, 0.0]


async def test_a_read_asked_for_by_best_effort_work_has_a_read_statements_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when what is left of a best-effort block's deadline bounds the wait or the
    statement of a registry read it asked for: the rows are every request's."""
    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    claim = ch.BestEffortClaim(
        ch.BestEffortSlots(limit=1), asyncio.Semaphore(1), deadline=time.monotonic() + 0.5
    )
    with ch.best_effort(claim):
        assert ch.class_timeout_s("read") <= 0.5
        assert await _a_reads_statement_time(monkeypatch) == [30.0, 30.0]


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

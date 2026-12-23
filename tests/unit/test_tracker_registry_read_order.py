"""The tracker source registry keeps the newest rows (`registry_sources._read`). Its
statements run side by side, so one can answer after a later one has: a read that
answers after a forced read with newer rows landed leaves the snapshot as it is."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from server.observability import degradations
from server.settings import settings
from server.tracker.app import registry_sources
from server.tracker.domain import sources


class _Read:
    """One read of the registry, whose statement answers with `host`'s row, or fails,
    when the test says. `refresh` reads as a request does (`refresh_db_sources`)."""

    def __init__(self, host: str, *, force: bool = False, refresh: bool = False) -> None:
        self.host = host
        self.began = asyncio.Event()
        self._ends = asyncio.Event()
        self._fails = False
        read = registry_sources.refresh_db_sources if refresh else registry_sources._read
        self.task: asyncio.Task[Any] = asyncio.create_task(read(force=force, ch=self))

    async def rows(self) -> list[dict[str, Any]]:
        self.began.set()
        await self._ends.wait()
        if self._fails:
            raise RuntimeError("the registry cannot be read")
        return [
            {"org": "acme", "name": "issues", "host": self.host, "database": "qa", "user": "reader"}
        ]

    async def answer(self) -> Any:
        """Let the statement answer: what the read then returns. A read that waits for
        another after its statement answered fails the case, where it would never end."""
        self._ends.set()
        await _turns(self.task.done)
        assert self.task.done(), "the read waits after its statement answered"
        return self.task.result()

    async def fail(self) -> Any:
        self._fails = True
        return await self.answer()


async def _turns(until: Callable[[], bool]) -> None:
    """Let the event loop run until `until()` holds, for a few turns at most."""
    for _ in range(10):
        if until():
            return
        await asyncio.sleep(0)


async def _begun(host: str, *, force: bool = False, refresh: bool = False) -> _Read:
    """A read whose statement has begun and has not answered. A read that waits for
    another before its statement fails the case, where it would never begin."""
    read = _Read(host, force=force, refresh=refresh)
    await _turns(read.began.is_set)
    assert read.began.is_set(), "the read waits before its statement"
    return read


def _snapshot() -> list[str]:
    return [source.host for source in sources.registered()]


@pytest.fixture(autouse=True)
def registry(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "_read_rows", _Read.rows)
    registry_sources.reset_for_tests()
    yield
    registry_sources.reset_for_tests()


async def test_a_plain_read_that_answers_after_the_forced_read_of_a_write_is_dropped() -> None:
    """Fails when the rows a plain read took before a write are installed over those of
    the forced read that followed the write."""
    plain = await _begun("before.example")
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    assert await plain.answer()
    assert _snapshot() == ["after.example"]


async def test_a_plain_read_that_began_while_the_forced_read_ran_is_dropped_too() -> None:
    """Fails when a plain statement that began after the forced one, and was answered by a
    replica that has not seen the write, is installed because it began later."""
    forced = await _begun("after.example", force=True)
    plain = await _begun("lagging.example")
    assert await forced.answer()
    assert await plain.answer()
    assert _snapshot() == ["after.example"]


async def test_a_plain_read_is_dropped_for_a_forced_read_whose_rows_were_replaced() -> None:
    """Fails when a plain read is dropped only while the snapshot holds a forced read's
    rows: one in flight when the forced read landed is older than the plain read that
    began after it."""
    early = await _begun("before.example")
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    later = await _begun("later.example")
    assert await later.answer()
    assert await early.answer()
    assert _snapshot() == ["later.example"]


async def test_a_dropped_refresh_answers_the_forced_reads_rows_and_leaves_them_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose refresh was dropped answers other rows than the
    snapshot's, or when the snapshot it left is due for a read at once."""
    monkeypatch.setattr(settings, "tracker_sources_refresh_seconds", 3600.0)
    plain = await _begun("before.example", refresh=True)
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    assert [source.host for source in await plain.answer()] == ["after.example"]
    assert registry_sources.loaded()
    again = _Read("unread.example", refresh=True)
    assert [source.host for source in await again.answer()] == ["after.example"]
    assert not again.began.is_set()


async def test_a_forced_read_that_answers_after_a_later_forced_read_is_dropped() -> None:
    """Fails when the forced read of one write is installed over that of a later write,
    or says it did not land: the snapshot holds rows read after its write."""
    first = await _begun("first-write.example", force=True)
    second = await _begun("second-write.example", force=True)
    assert await second.answer()
    assert await first.answer()
    assert _snapshot() == ["second-write.example"]


async def test_a_forced_read_lands_over_a_plain_read_that_began_after_it() -> None:
    """Fails when a forced read gives way to a plain read's rows: a change decides from
    the snapshot its forced read leaves, and a plain statement can lag."""
    forced = await _begun("after.example", force=True)
    plain = await _begun("lagging.example")
    assert await plain.answer()
    assert _snapshot() == ["lagging.example"]
    assert await forced.answer()
    assert _snapshot() == ["after.example"]


async def test_a_forced_read_overtaken_by_a_later_one_refuses_over_a_plain_reads_rows() -> None:
    """Fails when a forced read that answers after a later forced one puts its older rows
    back, or says it landed over the rows of the plain read that came between: that
    statement can lag, so nothing says the snapshot holds the write this read followed."""
    degradations.begin()
    first = await _begun("first-write.example", force=True)
    second = await _begun("second-write.example", force=True)
    assert await second.answer()
    plain = await _begun("lagging.example")
    assert await plain.answer()
    assert not await first.answer()
    assert _snapshot() == ["lagging.example"]
    assert degradations.current() == ["tracker: sources_registry_unread (Overtaken)"]


async def test_a_forced_read_that_failed_drops_no_plain_read() -> None:
    """Fails when a forced read counts as landed before its rows are installed."""
    plain = await _begun("plain.example")
    forced = await _begun("after.example", force=True)
    assert not await forced.fail()
    assert await plain.answer()
    assert _snapshot() == ["plain.example"]


async def test_a_read_cut_with_its_request_changes_nothing_for_the_reads_after_it() -> None:
    """Fails when a statement cancelled in flight leaves the later reads waiting, or
    counted behind it."""
    cut = await _begun("cut.example", force=True)
    cut.task.cancel()
    await _turns(cut.task.done)
    assert cut.task.cancelled(), "the read keeps waiting after its request was cut"
    plain = await _begun("plain.example")
    assert await plain.answer()
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    assert _snapshot() == ["after.example"]


async def test_a_read_does_not_wait_for_a_statement_in_flight() -> None:
    """Fails when one statement that does not answer keeps the other reads of the
    process waiting."""
    stuck = await _begun("stuck.example")
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    plain = await _begun("later.example")
    assert await plain.answer()
    assert _snapshot() == ["later.example"]
    assert not stuck.task.done()
    await stuck.answer()


async def test_reads_that_answer_in_the_order_they_began_each_land() -> None:
    """Fails when a read that no later forced read overtook is dropped."""
    for host, force in (
        ("plain.example", False),
        ("forced.example", True),
        ("later.example", False),
    ):
        read = await _begun(host, force=force)
        assert await read.answer()
        assert _snapshot() == [host]

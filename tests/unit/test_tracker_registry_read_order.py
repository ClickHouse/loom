"""The tracker source registry keeps the newest rows (`registry_sources._read`). Its
statements run side by side, so one can answer after a later one has: a read that
answers after a forced read which makes its rows the older ones leaves the snapshot as
it is, and says it landed."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.settings import settings
from server.tracker.app import registry_sources
from server.tracker.domain import sources


class _Read:
    """One read of the registry, whose statement answers with `host`'s row, or fails,
    when the test says."""

    def __init__(self, host: str, *, force: bool = False) -> None:
        self.host = host
        self.began = asyncio.Event()
        self._ends = asyncio.Event()
        self._fails = False
        self.task = asyncio.create_task(registry_sources._read(force=force, ch=self))

    async def rows(self) -> list[dict[str, Any]]:
        self.began.set()
        await self._ends.wait()
        if self._fails:
            raise RuntimeError("the registry cannot be read")
        return [
            {"org": "acme", "name": "issues", "host": self.host, "database": "qa", "user": "reader"}
        ]

    async def answer(self) -> bool:
        """Let the statement answer: whether the read says it landed."""
        self._ends.set()
        return await self.task

    async def fail(self) -> bool:
        self._fails = True
        return await self.answer()


async def _begun(host: str, *, force: bool = False) -> _Read:
    """A read whose statement has begun and has not answered. A read that waits for
    another before its statement fails the case here, where it would never begin."""
    read = _Read(host, force=force)
    for _ in range(10):
        if read.began.is_set():
            break
        await asyncio.sleep(0)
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


async def test_a_forced_read_lands_once_a_plain_read_replaced_the_later_forced_one() -> None:
    """Fails when a forced read leaves a plain read's rows in place because a later forced
    read landed at some point: the snapshot no longer holds that read's rows."""
    first = await _begun("first-write.example", force=True)
    second = await _begun("second-write.example", force=True)
    assert await second.answer()
    plain = await _begun("lagging.example")
    assert await plain.answer()
    assert _snapshot() == ["lagging.example"]
    assert await first.answer()
    assert _snapshot() == ["first-write.example"]


async def test_a_forced_read_that_failed_drops_no_plain_read() -> None:
    """Fails when a forced read counts as landed before its rows are installed."""
    plain = await _begun("plain.example")
    forced = await _begun("after.example", force=True)
    assert not await forced.fail()
    assert await plain.answer()
    assert _snapshot() == ["plain.example"]


async def test_a_read_does_not_wait_for_a_statement_in_flight() -> None:
    """Fails when one statement that does not answer keeps the other reads of the
    process waiting."""
    stuck = await _begun("stuck.example")
    forced = await _begun("after.example", force=True)
    assert await forced.answer()
    plain = await _begun("later.example")
    assert await plain.answer()
    assert not stuck.task.done()
    assert await stuck.answer()
    assert _snapshot() == ["later.example"]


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

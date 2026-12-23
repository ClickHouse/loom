"""The tracker source registry installs its reads in the order they started
(`registry_sources._read`): a plain read still in flight when a forced one starts lands
before it, never over it, and a plain read that finds a read in flight waits for it and
reads nothing more."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.tracker.app import registry_sources
from server.tracker.domain import sources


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


async def _started(task: asyncio.Task[Any]) -> None:
    """Let `task` run to its first wait."""
    for _ in range(3):
        await asyncio.sleep(0)
    assert not task.done()


async def _a_forced_read_follows_a_plain_one(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A plain read whose statement answers late with the rows of before a write, and a
    forced read started after it that reads the rows of after: the hosts the statement
    was asked for, in order, once both ended."""
    answer = asyncio.Event()
    asked: list[str] = []

    async def rows(_client: object) -> list[dict[str, Any]]:
        if not asked:
            asked.append("before the write")
            await answer.wait()
            return [_row("old.example")]
        asked.append("after the write")
        return [_row("new.example")]

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    plain = asyncio.create_task(registry_sources.refresh_db_sources(ch=object()))
    await _started(plain)
    forced = asyncio.create_task(registry_sources.refresh_db_sources(force=True, ch=object()))
    for _ in range(3):
        await asyncio.sleep(0)
    answer.set()
    assert _hosts(await forced) == ["new.example"]
    await plain
    return asked


async def test_a_plain_read_in_flight_never_lands_over_the_forced_read_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rows a plain read took before a write are installed over those of
    the forced read that followed the write."""
    asked = await _a_forced_read_follows_a_plain_one(monkeypatch)
    assert asked == ["before the write", "after the write"]
    assert _hosts(sources.registered()) == ["new.example"]
    # The snapshot is the forced read's, so a plain refresh finds it fresh.
    assert _hosts(await registry_sources.refresh_db_sources(ch=object())) == ["new.example"]
    assert len(asked) == 2


async def test_a_plain_read_that_finds_a_read_in_flight_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = asyncio.Event()
    statements = 0

    async def rows(_client: object) -> list[dict[str, Any]]:
        nonlocal statements
        statements += 1
        await answer.wait()
        return [_row("one.example")]

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    first = asyncio.create_task(registry_sources.refresh_db_sources(ch=object()))
    await _started(first)
    others = [
        asyncio.create_task(registry_sources.refresh_db_sources(ch=object())) for _ in range(3)
    ]
    await _started(others[-1])
    answer.set()
    for read in (first, *others):
        assert _hosts(await read) == ["one.example"]
    assert statements == 1


async def test_plain_reads_that_waited_on_a_failed_read_do_not_each_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry that cannot be read costs the requests that arrive during one read one
    statement's wait, not one each in turn."""
    answer = asyncio.Event()
    statements = 0

    async def rows(_client: object) -> list[dict[str, Any]]:
        nonlocal statements
        statements += 1
        await answer.wait()
        raise RuntimeError("the registry cannot be read")

    monkeypatch.setattr(registry_sources, "_read_rows", rows)
    first = asyncio.create_task(registry_sources.refresh_db_sources(ch=object()))
    await _started(first)
    others = [
        asyncio.create_task(registry_sources.refresh_db_sources(ch=object())) for _ in range(3)
    ]
    await _started(others[-1])
    answer.set()
    for read in (first, *others):
        assert await read == []
    assert statements == 1
    assert not registry_sources.loaded()
    # The next request finds no read in flight and asks again.
    answer.clear()
    again = asyncio.create_task(registry_sources.refresh_db_sources(ch=object()))
    await _started(again)
    assert statements == 2
    answer.set()
    await again


def test_each_event_loop_orders_its_own_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock binds to the loop its first waiter ran on: a second loop's reads take a lock
    of their own, as the CLI's and a test's loops need."""
    for _ in range(2):
        # The snapshot alone is emptied: the second loop meets the first one's lock.
        sources.set_registered([])
        monkeypatch.setattr(registry_sources, "_LOADED_AT", 0.0)
        asked = asyncio.run(_a_forced_read_follows_a_plain_one(monkeypatch))
        assert asked == ["before the write", "after the write"]
        assert _hosts(sources.registered()) == ["new.example"]

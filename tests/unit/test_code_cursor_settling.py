"""Cursor pool retries keep the original scope and stop at the first visible row."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.code.app import search_cursor as paging
from server.code.app.search import shared
from tests.unit.clock_fake import ManualClock


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(100)
    monkeypatch.setattr(shared, "time", clock)
    monkeypatch.setattr(shared, "asyncio", SimpleNamespace(sleep=clock.async_sleep))
    return clock


@pytest.mark.parametrize("kind", ["s", "g"])
@pytest.mark.parametrize(
    ("visible_ms", "expected"),
    [
        (0, [0]),
        (200, [0, 225]),
        (300, [0, 225, 350]),
        (650, [0, 225, 350, 700]),
        (1000, [0, 225, 350, 700, 1050]),
        (None, [0, 225, 350, 700, 1050]),
    ],
)
async def test_pool_visibility(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    kind: str,
    visible_ms: int | None,
    expected: list[int],
) -> None:
    key = paging.pool_key(kind, "run.scope")
    row: dict[str, object] = {"indexed_commit": "a" * 40, "payload": {"route": "hybrid"}}
    reads = []

    async def read(org: str, ns: str, lookup: str) -> dict[str, object] | None:
        assert (org, ns, lookup) == ("org", "space", key)
        elapsed = round((clock.t - 100) * 1000)
        reads.append(elapsed)
        return row if visible_ms is not None and elapsed >= visible_ms else None

    monkeypatch.setattr(paging, "get_pool", read)
    result = await shared._read_pool_settling("org", "space", key, {"t": 100})
    assert result is (row if visible_ms is not None else None)
    assert reads == expected
    assert len(clock.sleeps) == len(reads) - 1


@pytest.mark.parametrize("fields", [{}, {"t": 96}, {"t": 97}])
@pytest.mark.parametrize("row", [None, {"payload": {}}])
async def test_old_cursor_still_reads_once(
    monkeypatch: pytest.MonkeyPatch,
    clock: ManualClock,
    fields: dict[str, int],
    row: dict[str, object] | None,
) -> None:
    read = AsyncMock(return_value=row)
    monkeypatch.setattr(paging, "get_pool", read)
    assert await shared._read_pool_settling("o", "n", "k", fields) is row
    read.assert_awaited_once_with("o", "n", "k")
    assert clock.sleeps == []


async def test_cursor_ages_out_while_waiting(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    clock.advance(2.7)
    read = AsyncMock(return_value=None)
    monkeypatch.setattr(paging, "get_pool", read)
    assert await shared._read_pool_settling("o", "n", "k", {"t": 100}) is None
    # The last wait started while fresh, so it still gets its read.
    assert read.await_count == 3
    assert clock.sleeps == pytest.approx([0.225, 0.125])


async def test_wall_clock_adjustment_does_not_move_retry_slots(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    wall = ManualClock(100)
    monkeypatch.setattr(shared, "time", SimpleNamespace(time=wall.time, monotonic=clock.monotonic))

    async def read(*_: str) -> None:
        if clock.sleeps:
            wall.advance(0.5)

    monkeypatch.setattr(paging, "get_pool", read)
    assert await shared._read_pool_settling("o", "n", "k", {"t": 100}) is None
    assert clock.sleeps == pytest.approx([0.225, 0.125, 0.350, 0.350])


@pytest.mark.parametrize(
    ("retry_ms", "expected"),
    [
        (40, [0, 325, 450, 800, 1150]),
        (200, [0, 325, 800, 1150]),
        (500, [0, 325, 1150]),
        (900, [0, 325]),
    ],
)
async def test_slow_reads_skip_elapsed_slots(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, retry_ms: int, expected: list[int]
) -> None:
    reads = []

    async def read(*_: str) -> None:
        reads.append(round((clock.t - 100) * 1000))
        if len(reads) == 1:
            clock.advance(0.1)
        elif len(reads) == 2:
            clock.advance(retry_ms / 1000)

    monkeypatch.setattr(paging, "get_pool", read)
    assert await shared._read_pool_settling("o", "n", "k", {"t": 100}) is None
    assert reads == expected
    assert all(wait > 0 for wait in clock.sleeps)


@pytest.mark.parametrize("during", ["wait", "read"])
async def test_cancellation_stops_polling(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, during: str
) -> None:
    read = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr(paging, "get_pool", read)
    if during == "wait":
        wait = AsyncMock(side_effect=asyncio.CancelledError())
        monkeypatch.setattr(shared, "asyncio", SimpleNamespace(sleep=wait))
    with pytest.raises(asyncio.CancelledError):
        await shared._read_pool_settling("o", "n", "k", {"t": 100})
    assert read.await_count == (1 if during == "wait" else 2)

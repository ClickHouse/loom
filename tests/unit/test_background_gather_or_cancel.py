"""`gather_or_cancel` re-raises the first error unwrapped, and only once every
sibling has been cancelled and has stopped; `bounded_gather` on it starts no awaitable
after the first failure."""

from __future__ import annotations

import asyncio

import pytest

from server.core.background import bounded_gather, gather_or_cancel


@pytest.mark.asyncio
async def test_the_first_error_escapes_unwrapped_once_its_siblings_stopped() -> None:
    stopped: list[str] = []

    async def fails() -> None:
        await asyncio.sleep(0)
        raise ValueError("first")

    async def slow() -> None:
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append("slow")

    async def fails_on_cancel() -> None:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            raise RuntimeError("second") from None  # absorbed: the first error wins

    with pytest.raises(ValueError, match="first"):
        await gather_or_cancel(fails(), slow(), fails_on_cancel())
    assert stopped == ["slow"]  # stopped before the error reached the caller


@pytest.mark.asyncio
async def test_with_no_error_it_returns_every_result_in_order() -> None:
    async def value(n: int) -> int:
        await asyncio.sleep(0)
        return n

    assert await gather_or_cancel(value(1), value(2)) == [1, 2]


@pytest.mark.asyncio
async def test_bounded_gather_starts_nothing_after_the_first_failure() -> None:
    """Fails when an awaitable whose slot the first failure freed is started: its work
    would begin only to be cancelled. The one never started is closed, not left to warn
    that it was never awaited."""
    started: list[str] = []
    stopped: list[str] = []

    async def fails() -> None:
        started.append("fails")
        await asyncio.sleep(0.01)
        raise ValueError("first")

    async def slow(name: str) -> None:
        started.append(name)
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(name)

    waiting = slow("waiting")
    with pytest.raises(ValueError, match="first"):
        await bounded_gather(2, [slow("running"), fails(), waiting])
    assert (started, stopped) == (["running", "fails"], ["running"])
    assert waiting.cr_frame is None, "closed"


@pytest.mark.asyncio
async def test_bounded_gather_with_return_exceptions_still_runs_each_awaitable() -> None:
    """Fails when a failure stops the awaitables after it while each result is asked."""

    async def value(n: int) -> int:
        await asyncio.sleep(0)
        if n == 1:
            raise ValueError("one")
        return n

    got = await bounded_gather(1, [value(n) for n in range(3)], return_exceptions=True)
    assert got[0] == 0 and isinstance(got[1], ValueError) and got[2] == 2

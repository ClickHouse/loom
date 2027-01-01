"""`gather_or_cancel` re-raises the first error unwrapped, and only once every
sibling has been cancelled and has stopped; `bounded_gather` on it starts no awaitable
after the first failure and closes every coroutine it never started, and gathers that share
a semaphore hold its slots between them."""

from __future__ import annotations

import asyncio
import inspect

import pytest

from server.core.background import bounded_gather, gather_or_cancel, gather_pair_or_cancel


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
async def test_a_pair_answers_both_results_in_order_and_cancels_on_the_first_error() -> None:
    """Fails when `gather_pair_or_cancel` answers its two results in another order or
    shape, or lets the second awaitable run on once the first has failed."""
    stopped: list[str] = []

    async def word() -> str:
        await asyncio.sleep(0)
        return "two"

    async def number() -> int:
        return 1

    async def fails() -> int:
        raise ValueError("first")

    async def slow() -> str:
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append("slow")
        return "never"

    assert await gather_pair_or_cancel(number(), word()) == (1, "two")
    with pytest.raises(ValueError, match="first"):
        await gather_pair_or_cancel(fails(), slow())
    assert stopped == ["slow"]


class _Stopped(BaseException):
    """A failure that is not an Exception, as a stopped pass's is."""


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ValueError, _Stopped])
async def test_bounded_gather_starts_nothing_after_the_first_failure(
    error: type[BaseException],
) -> None:
    """Fails when an awaitable whose slot the first failure freed is started, a failure
    that is a BaseException alone included: its work would begin only to be cancelled.
    The one never started is closed, not left to warn that it was never awaited."""
    started: list[str] = []
    stopped: list[str] = []

    async def fails() -> None:
        started.append("fails")
        await asyncio.sleep(0.01)
        raise error("first")

    async def slow(name: str) -> None:
        started.append(name)
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(name)

    waiting = slow("waiting")
    with pytest.raises(error, match="first"):
        await bounded_gather(2, [slow("running"), fails(), waiting])
    assert (started, stopped) == (["running", "fails"], ["running"])
    assert inspect.getcoroutinestate(waiting) == inspect.CORO_CLOSED


@pytest.mark.asyncio
async def test_bounded_gather_starts_no_sibling_after_a_failure_in_the_first_step() -> None:
    """Fails when a failure in an awaitable's first step lets its siblings start, though
    the limit leaves each a slot: their tasks run their first steps after the failure,
    and their work would begin only to be cancelled. They are closed, not left to warn
    that they were never awaited."""
    started: list[str] = []

    async def fails() -> None:
        started.append("fails")
        raise ValueError("first")

    async def slow(name: str) -> None:
        started.append(name)
        await asyncio.sleep(60)

    siblings = [slow("second"), slow("third")]
    with pytest.raises(ValueError, match="first"):
        await bounded_gather(4, [fails(), *siblings])
    assert started == ["fails"]
    assert [inspect.getcoroutinestate(aw) for aw in siblings] == [inspect.CORO_CLOSED] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("turns", [1, 2], ids=["before the tasks run", "while two wait"])
@pytest.mark.parametrize("return_exceptions", [False, True])
async def test_a_cancelled_bounded_gather_closes_every_coroutine_it_never_started(
    turns: int, return_exceptions: bool
) -> None:
    """Fails when a coroutine of a cancelled gather is left unclosed, to warn that it was
    never awaited: one waiting for a slot, or one whose task the cancel reached before its
    first step (a deadline that ends the caller in the loop turn the gather began)."""
    stopped: list[int] = []

    async def slow(n: int) -> None:
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(n)

    aws = [slow(n) for n in range(3)]
    gather = asyncio.create_task(bounded_gather(1, aws, return_exceptions=return_exceptions))
    for _ in range(turns):
        await asyncio.sleep(0)
    gather.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gather
    assert stopped == ([0] if turns > 1 else [])
    assert [inspect.getcoroutinestate(aw) for aw in aws] == [inspect.CORO_CLOSED] * 3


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


async def test_bounded_gathers_sharing_a_semaphore_hold_its_slots_between_them() -> None:
    """Two gathers on one semaphore of 2 run no more than 2 awaitables at once between them;
    one's failure starts none of its own after it, and the other's still run."""
    slots = asyncio.Semaphore(2)
    running, most, started = 0, 0, []

    async def work(name: str, fails: bool = False) -> str:
        nonlocal running, most
        running += 1
        most = max(most, running)
        started.append(name)
        try:
            await asyncio.sleep(0)
            if fails:
                raise RuntimeError(name)
            return name
        finally:
            running -= 1

    failing = bounded_gather(slots, [work("a1", fails=True), work("a2"), work("a3")])
    going = bounded_gather(slots, [work("b1"), work("b2"), work("b3")])
    got = await asyncio.gather(failing, going, return_exceptions=True)
    assert isinstance(got[0], RuntimeError) and got[1] == ["b1", "b2", "b3"]
    assert most == 2 and "a3" not in started

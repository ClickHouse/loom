"""`gather_edit_reads` bounds concurrency, propagates a failed read's error with its own
cause, and raises a pending caller cancel once every sibling read has stopped."""

from __future__ import annotations

import asyncio

import pytest

from server.code.api.models_symbol import EDIT_CONTEXT_MAX_NAMES
from server.code.app.symbol.edit_reads_gate import gather_edit_reads


@pytest.mark.asyncio
async def test_a_cancel_while_siblings_wind_down_reaches_the_caller() -> None:
    """A cancel that lands after one read failed, while a sibling read is still stopping,
    reaches the caller as `CancelledError` once the sibling has stopped."""
    winding = asyncio.Event()
    stopped = False

    async def read(item: str) -> None:
        nonlocal stopped
        if item == "fails":
            await asyncio.sleep(0)
            raise ValueError("read failed")
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            winding.set()
            for _ in range(5):  # a read that takes a few loop turns to stop once cancelled
                await asyncio.sleep(0)
            stopped = True
            raise

    batch = asyncio.create_task(gather_edit_reads(["waits", "fails"], read))
    await asyncio.wait_for(winding.wait(), 5)
    batch.cancel("caller stopped")
    with pytest.raises(asyncio.CancelledError, match="caller stopped"):
        await batch
    assert stopped
    assert batch.cancelling() == 1


@pytest.mark.asyncio
async def test_an_outer_timeout_while_siblings_wind_down_raises_timeout_and_leaves_no_cancel() -> (
    None
):
    """`asyncio.timeout` cancels once and uncancels once on exit; a timeout landing while
    siblings wind down raises `TimeoutError` and leaves `cancelling() == 0`."""
    winding = asyncio.Event()

    async def read(item: str) -> None:
        if item == "fails":
            await asyncio.sleep(0)
            raise ValueError("read failed")
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            winding.set()
            for _ in range(5):
                await asyncio.sleep(0)
            raise

    async def run() -> int:
        task = asyncio.current_task()
        assert task is not None
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as scope:

                async def fire() -> None:
                    await winding.wait()
                    scope.reschedule(asyncio.get_running_loop().time())

                trigger = asyncio.create_task(fire())
                try:
                    await gather_edit_reads(["waits", "fails"], read)
                finally:
                    await trigger
        await asyncio.sleep(0)  # no lingering cancel fires on the next await
        return task.cancelling()

    assert await run() == 0


@pytest.mark.asyncio
async def test_a_failed_read_without_external_cancel_raises_its_error_and_leaves_cancelling_zero() -> (
    None
):
    """Without an external cancel, a failed read raises its own error with its original
    cause, cancels running and queued reads, and leaves `cancelling() == 0`."""
    cause = KeyError("missing")
    started: list[int] = []
    sibling_cancelled = False

    async def read(index: int) -> int:
        nonlocal sibling_cancelled
        started.append(index)
        if index == 1:
            await asyncio.sleep(0)
            raise ValueError("bad read") from cause
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            sibling_cancelled = True
            raise
        return index

    items = list(range(EDIT_CONTEXT_MAX_NAMES + 4))
    batch = asyncio.create_task(gather_edit_reads(items, read))
    with pytest.raises(ValueError, match="bad read") as exc_info:
        await batch
    assert exc_info.value.__cause__ is cause
    assert sibling_cancelled
    assert len(started) <= EDIT_CONTEXT_MAX_NAMES
    assert batch.cancelling() == 0


@pytest.mark.asyncio
async def test_first_raised_selects_the_preferred_exception_type() -> None:
    """When multiple reads fail concurrently, `first_raised` is raised ahead of an earlier
    other error."""

    class PreferredError(Exception):
        pass

    both_started = asyncio.Event()
    started = 0

    async def read(item: str) -> None:
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await both_started.wait()
        if item == "other":
            raise RuntimeError("other failure")
        raise PreferredError("preferred failure")

    with pytest.raises(PreferredError, match="preferred failure"):
        await gather_edit_reads(["other", "preferred"], read, first_raised=PreferredError)


@pytest.mark.asyncio
async def test_empty_and_ordered_results_respect_the_concurrency_bound() -> None:
    """Results keep input order, an empty batch returns `[]`, and at most
    `EDIT_CONTEXT_MAX_NAMES` reads run at once."""
    assert await gather_edit_reads([], lambda x: asyncio.sleep(0, result=x)) == []

    active = 0
    peak = 0

    async def read(index: int) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return index * 2
        finally:
            active -= 1

    items = list(range(EDIT_CONTEXT_MAX_NAMES * 2))
    assert await gather_edit_reads(items, read) == [i * 2 for i in items]
    assert peak == EDIT_CONTEXT_MAX_NAMES

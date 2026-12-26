"""`fail_closed.gather_noted`: the reads of many keys side by side within one bound, in
order, a failed read any of them notes noted for the caller, and no read made before its
turn, so none that a failure stops is left unawaited."""

from __future__ import annotations

import asyncio
import gc
import warnings
from collections.abc import Awaitable

import pytest

from server.auth import fail_closed


@pytest.mark.asyncio
async def test_a_failure_stops_the_reads_after_it_before_any_is_made() -> None:
    """Fails when a read waiting for a slot is made before its turn: the failure stops
    it, and a coroutine made and never awaited warns once it is collected."""
    made: list[int] = []

    async def answer(key: int) -> int:
        await asyncio.sleep(0)
        if key == 0:
            raise ConnectionError("the grants could not be read")
        return key

    def read(key: int) -> Awaitable[int]:
        made.append(key)
        return answer(key)

    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        with pytest.raises(ConnectionError):
            await fail_closed.gather_noted(read, range(3 * fail_closed.NOTED_READS_AT_ONCE))
        gc.collect()
    assert made == list(range(fail_closed.NOTED_READS_AT_ONCE))
    # Only this test's reads: the collection may finalize what an earlier test left behind.
    unawaited = f"coroutine '{answer.__qualname__}' was never awaited"
    assert not [w for w in warned if unawaited in str(w.message)]


@pytest.mark.asyncio
async def test_a_failed_read_any_of_them_notes_is_noted_for_the_caller() -> None:
    async def read(key: int) -> int:
        await asyncio.sleep(0)
        if key == 2:
            fail_closed.note_unreadable()
        return key

    fail_closed.reset()
    assert await fail_closed.gather_noted(read, range(5)) == [0, 1, 2, 3, 4]
    assert fail_closed.unreadable()

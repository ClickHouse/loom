"""Slots a process hands out per event loop.

A module-level `asyncio.Semaphore` binds to the first loop that waits on it, and a later
loop (a test's own loop, a worker started with `asyncio.run`) then fails with "bound to a
different event loop": each loop gets its own semaphore, dropped with the loop.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from server.core.ch import acquire_slot
from server.core.errors import RateLimitedError

LoopSemaphores = weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]


def loop_semaphore(registry: LoopSemaphores, size: int) -> asyncio.Semaphore:
    """The running loop's semaphore in `registry`, of `size` slots."""
    loop = asyncio.get_running_loop()
    slots = registry.get(loop)
    if slots is None:
        slots = registry[loop] = asyncio.Semaphore(size)
    return slots


@asynccontextmanager
async def org_shared_slot(
    held: dict[str, int],
    org: str,
    org_limit: int,
    slots: asyncio.Semaphore,
    what: str,
    *,
    org_busy: str,
    org_reason: str,
    busy_reason: str,
    wait_s: float | None = None,
) -> AsyncIterator[None]:
    """One of the org's `org_limit` slots, counted in `held` (429 RATE_LIMITED `org_reason`
    past them), then one of `slots` (503 OVERLOADED `busy_reason` after `wait_s`,
    `ch_pool_wait_ms` when None). The org's count is checked and taken with no await
    between, and its key is deleted when it returns to 0."""
    count = held.get(org, 0)
    if count >= org_limit:
        raise RateLimitedError(org_busy, retry_after_s=2, reason=org_reason)
    held[org] = count + 1
    try:
        await acquire_slot(slots, what, wait_s=wait_s, reason=busy_reason)
        try:
            yield
        finally:
            slots.release()
    finally:
        if held[org] > 1:
            held[org] -= 1
        else:
            del held[org]

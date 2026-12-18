"""Slots a process hands out per event loop.

A module-level `asyncio.Semaphore` binds to the first loop that waits on it, and a later
loop (a test's own loop, a worker started with `asyncio.run`) then fails with "bound to a
different event loop": each loop gets its own semaphore, or its own value of any kind
(`loop_value`). A semaphore a task has waited on refers to its loop, so that loop's entry
stays for the life of the process.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Callable

LoopSemaphores = weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]


def loop_value[T](
    registry: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, T], make: Callable[[], T]
) -> T:
    """The running loop's value in `registry`, made by `make` on the loop's first use."""
    loop = asyncio.get_running_loop()
    value = registry.get(loop)
    if value is None:
        value = registry[loop] = make()
    return value


def loop_semaphore(registry: LoopSemaphores, size: int) -> asyncio.Semaphore:
    """The running loop's semaphore in `registry`, of `size` slots."""
    return loop_value(registry, lambda: asyncio.Semaphore(size))

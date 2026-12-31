"""The event loop's worst stall while one step runs: a heartbeat ticks every 10 ms beside
it, and the longest wait past a tick is how long the step held the loop. A bound relative
to the work the step moved off the loop (`took`, as its thread timed it) holds on a
loaded machine too, which slows both:

    got, lag = await worst_lag(step())
    assert lag < max(0.05, took / 2)
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable

TICK_S = 0.01


async def worst_lag[T](step: Awaitable[T]) -> tuple[T, float]:
    """`step`'s result, and the longest a heartbeat tick waited past its time while it
    ran."""
    lags: list[float] = []
    done = asyncio.Event()

    async def beat() -> None:
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(TICK_S)
            now = time.perf_counter()
            lags.append(now - last - TICK_S)
            last = now

    ticking = asyncio.create_task(beat())
    await asyncio.sleep(0)  # the heartbeat starts before the step
    try:
        got = await step
    finally:
        done.set()
        await ticking
    return got, max(lags, default=0.0)

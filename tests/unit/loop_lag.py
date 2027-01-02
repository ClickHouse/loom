"""The event loop's worst stall while one step runs: a heartbeat ticks every 10 ms beside
it, and the longest wait past a tick is how long the step held the loop. A bound relative
to the work the step moved off the loop (`took`, as its thread timed it) holds on a
loaded machine too, which slows both:

    got, lag = await worst_lag(step())
    assert lag < max(0.05, took / 2)

`threads_of` records the thread each call of a function runs on, which for work moved off
the loop is never the loop's.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections.abc import Awaitable
from typing import Any

import pytest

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
    # No garbage collection while the step runs: a full one holds the loop whatever the
    # step does, about 0.2 s in a test process's heap. It comes back as it was.
    collecting = gc.isenabled()
    gc.disable()
    try:
        got = await step
    finally:
        done.set()
        try:
            await ticking
        finally:
            if collecting:
                gc.enable()
    return got, max(lags, default=0.0)


def threads_of(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> list[threading.Thread]:
    """The thread of each later call of `owner.name`, which runs as before."""
    threads: list[threading.Thread] = []
    original = getattr(owner, name)

    def recorded(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.current_thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, recorded)
    return threads

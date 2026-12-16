"""CPU-bound extraction work, off the event loop and a few at a time.

The ingest's extractor walks (call names, edge resolution, call guards, chunking) are pure
Python over a parse tree. Run on the loop they hold it for as long as the file takes (seconds
for a generated table), and every other worker of the process, the supervisor's lease renewal
included, waits behind them. Run in threads they hold the interpreter's one GIL instead:
threads do not make the walks faster (a hundred files of this tree's own edge stage took
61, 75 and 81 s at 1, 4 and 32 at once), but each runnable thread is a turn in the queue for
the GIL that the loop's own steps join, so the loop's lag grows with the number of walks at
once (p99 0.09 s, 0.28 s and 1.8 s; one 2.6 s step at 32). `off_loop` runs `fn` in a thread
and lets at most `code_ingest_cpu_threads` of them run at once on the running event loop
(one gate per loop), however many lanes, dependents batches and rounds ask. A cancelled
caller keeps its slot until the thread actually finishes, so the bound still holds when
an ingest pass, round budget or timeout cancels waiting work.
"""

from __future__ import annotations

import asyncio
import contextvars
import weakref
from collections.abc import Callable
from typing import Any

from server.settings import settings

# One gate per running loop (a semaphore belongs to the loop that first waits on it).
_GATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)


def _gate() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    size = max(1, int(settings.code_ingest_cpu_threads))
    held = _GATES.get(loop)
    if held is None or held[0] != size:
        # A changed setting takes effect for the next waiters; work already inside the old
        # gate finishes under it.
        held = (size, asyncio.Semaphore(size))
        _GATES[loop] = held
    return held[1]


async def off_loop[T](fn: Callable[..., T], /, *args: Any) -> T:
    """`fn(*args)` in a worker thread, among at most `code_ingest_cpu_threads` such calls
    on this loop. The slot is held until the thread finishes, not until the awaiting task
    stops waiting, so cancellation cannot start more walks than the bound allows."""
    gate = _gate()
    loop = asyncio.get_running_loop()
    ctx = contextvars.copy_context()

    def call() -> T:
        try:
            return ctx.run(fn, *args)
        finally:
            try:
                loop.call_soon_threadsafe(gate.release)
            except RuntimeError:
                pass  # the loop closed while the walk ran; its gate went with it

    await gate.acquire()
    try:
        work = loop.run_in_executor(None, call)
    except BaseException:
        gate.release()
        raise
    return await asyncio.shield(work)

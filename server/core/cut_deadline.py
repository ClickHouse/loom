"""When a caller cancels the current task at a deadline of its own.

`search.query` cancels a section still running at its deadline, and the section then
serves none of its hits; its sections and a section's last step carry that deadline here.
So do the other callers that cut a search which can wait for the local reranker's slot:
memory search's re-read and retry passes (`wait_for`), context.pack's sections, an
assistant answer's tool calls and code.search's namespace and repository-group fan-out.
A wait inside that bounds itself by what is left reads `left_s` and ends first, so the
task answers with what it has: the knowledge section's wait for its sources' states
(`coverage_sources.beside`) reads it once, and the local reranker's wait for its
inference slot again as it waits, since the cut can move out while another call is a
provider wait (`sections.BudgetDeadline`). The tasks started inside `cut_by` carry it in
their context; outside, `left_s()` is `math.inf`, though another bound (a code.search
stage deadline, a caller's timeout) may still cancel the task.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_left: ContextVar[Callable[[], float] | None] = ContextVar("loom_cut_left", default=None)


@contextmanager
def cut_by(left: Callable[[], float]) -> Iterator[None]:
    """Declares that the caller cancels the tasks started inside once `left()`, seconds
    read again on every call, reaches 0; it cancels nothing itself. Inside another
    `cut_by`, the sooner of the two cuts holds."""
    outer = _left.get()
    token = _left.set(left if outer is None else lambda: min(left(), outer()))
    try:
        yield
    finally:
        _left.reset(token)


def left_s() -> float:
    """Seconds before the current task is cut (`cut_by`); `math.inf` when nothing cuts it."""
    left = _left.get()
    return math.inf if left is None else left()


async def wait_for[T](aw: Awaitable[T], timeout_s: float) -> T:
    """`asyncio.wait_for(aw, timeout_s)`, its cut declared to the waits inside (`cut_by`),
    from before the timer starts, so they never count on a later one."""
    loop = asyncio.get_running_loop()
    ends = loop.time() + timeout_s
    with cut_by(lambda: ends - loop.time()):
        return await asyncio.wait_for(aw, timeout_s)

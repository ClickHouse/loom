"""When a caller cancels the current task at a deadline of its own.

`search.query` cancels a section still running at its deadline, and the section then
serves none of its hits; its sections and a section's last step carry that deadline here
(`cut_by`), a cut that moves out while another call is a provider wait
(`sections.BudgetDeadline`). The other callers that cut a search which can wait for the
local reranker's slot declare a fixed cut (`cut_at`): memory search's re-read and retry
passes (`wait_for`), context.pack's sections, an assistant answer's tool calls and
code.search's namespace and repository-group fan-out, when its own timeout ends before
the request's budget. A wait inside that bounds itself by what is left reads `left_s`,
which counts every cut, and ends first, so the task answers with what it has: the
knowledge section's wait for its sources' states (`coverage_sources.beside`) reads it
once, and the local reranker's wait for its inference slot again as it waits, since a
moving cut can move out meanwhile. Work its caller cannot cancel once started, a
search's local inference, is fitted, stopped and judged by the soonest fixed cut alone
(`fixed_at`), whether the search waited for the slot or found it free: a moving one may
yet leave it the time. The tasks started inside a cut carry it in their context;
outside, `left_s()` is `math.inf`, though another bound (a code.search stage deadline, a
caller's timeout) may still cancel the task.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_left: ContextVar[Callable[[], float] | None] = ContextVar("loom_cut_left", default=None)
# the loop time of the soonest fixed cut (`cut_at`) the current task runs under
_fixed: ContextVar[float] = ContextVar("loom_cut_fixed", default=math.inf)


@contextmanager
def cut_by(left: Callable[[], float]) -> Iterator[None]:
    """Declares that the caller cancels the tasks started inside once `left()`, seconds
    read again on every call, reaches 0, a cut that can move out (`search.query`'s
    sections); it cancels nothing itself. Inside another cut, the sooner of the two holds
    for `left_s`, and a fixed one outside it still holds for `fixed_at`."""
    outer = _left.get()
    token = _left.set(left if outer is None else lambda: min(left(), outer()))
    try:
        yield
    finally:
        _left.reset(token)


@contextmanager
def cut_at(ends: float) -> Iterator[None]:
    """Declares that the caller cancels the tasks started inside at the loop time `ends`,
    which does not move; it cancels nothing itself. Inside another cut, the sooner holds
    for `left_s`, and the sooner fixed one for `fixed_at`."""
    loop = asyncio.get_running_loop()
    token = _fixed.set(min(ends, _fixed.get()))
    try:
        with cut_by(lambda: ends - loop.time()):
            yield
    finally:
        _fixed.reset(token)


def left_s() -> float:
    """Seconds before the current task is cut (`cut_by`, `cut_at`); `math.inf` when nothing
    cuts it."""
    left = _left.get()
    return math.inf if left is None else left()


def fixed_at() -> float:
    """The loop time of the soonest fixed cut of the current task (`cut_at`); `math.inf`
    when none does."""
    return _fixed.get()


async def wait_for[T](aw: Awaitable[T], timeout_s: float) -> T:
    """`asyncio.wait_for(aw, timeout_s)`, its cut declared to the waits inside (`cut_at`),
    from before the timer starts, so they never count on a later one."""
    loop = asyncio.get_running_loop()
    with cut_at(loop.time() + timeout_s):
        return await asyncio.wait_for(aw, timeout_s)

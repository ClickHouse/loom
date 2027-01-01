"""When a caller cancels the current task at a deadline of its own.

`search.query` cancels a section still running at its deadline, and the section then
serves none of its hits; its sections and a section's last step carry that deadline here
(`cut_by`), a cut that moves out while another call is a provider wait
(`sections.BudgetDeadline`). The other callers that cut a search which can wait for the
local reranker's slot declare a fixed cut (`cut_at`): memory search's re-read and retry
passes (`wait_for`), context.pack's sections, an assistant answer's tool calls and
code.search's namespace and repository-group fan-out, when its own timeout ends before
the request's budget. A code answer's lessons read declares the bound of its file reads
the same way (`path_lessons._read_paths`). A wait inside that bounds itself by what is
left reads `left_s`, which counts every cut, and ends first, so the task answers with
what it has: the knowledge section's wait for its sources' states
(`coverage_sources.beside`) reads it once, a listing's comparison of its definitions
(`dispute_mark.row_marks`) takes at most half of it, and the local reranker's wait for its
inference slot reads it again as it waits, since a moving cut can move out meanwhile.
The knowledge reranker (`knowledge_search._rerank`) reads it before its call, making
none with no time left, and again as the call runs (`ahead`). Work its caller cannot
cancel once started, a search's local inference, is fitted, stopped and judged by the
soonest fixed cut alone (`fixed_at`), whether the search waited for the slot or found it
free: a moving one may yet leave it the time. The tasks started inside a cut carry it in
their context; outside one, or in a context that left it (`leave_cuts`, as the mentor's
per-token profile read does), `left_s()` is `math.inf`, though another bound (a
code.search stage deadline, a caller's timeout) may still cancel the task. A wait for
other tasks until a reserve before the cut (`wait_before_cut`) is how `search.query` waits
for its sections and a search for its facet counts.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import Context, ContextVar

from server.core.background import retrieve_task

_left: ContextVar[Callable[[], float] | None] = ContextVar("loom_cut_left", default=None)
# the loop time of the soonest fixed cut (`cut_at`) the current task runs under
_fixed: ContextVar[float] = ContextVar("loom_cut_fixed", default=math.inf)
# not a setting: how often a wait bounded by the cut reads what is left again (`ahead`,
# `wait_before_cut`), since a provider wait can move the cut out
RECHECK_S = 0.25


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


def leave_cuts(ctx: Context) -> Context:
    """`ctx` without the cuts it carries, for work shared beyond the caller that declared
    them, which that caller never cancels."""
    ctx.run(_left.set, None)
    ctx.run(_fixed.set, math.inf)
    return ctx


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


async def ahead[T](aw: Awaitable[T], reserve_s: float) -> T:
    """The result of `aw`, unless what is left before the cut (`left_s`) reaches
    `reserve_s` first: then `aw` is cancelled and TimeoutError raised, so the task answers
    with what it has before it is cut. What is left is read again as `aw` runs, since it
    can fall during a provider wait (`sections.BudgetDeadline`). With no cut, `aw` is
    awaited as it is."""
    if math.isinf(left_s()):
        return await aw
    task = asyncio.ensure_future(aw)
    try:
        while (wait_s := left_s() - reserve_s) > 0:
            done, _ = await asyncio.wait((task,), timeout=min(wait_s, RECHECK_S))
            if done:
                return task.result()
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(retrieve_task)
    raise TimeoutError


async def wait_before_cut[T](
    tasks: Iterable[asyncio.Task[T]], reserve_s: float = 0.0, *, left: Callable[[], float] = left_s
) -> set[asyncio.Task[T]]:
    """Wait for `tasks` until `reserve_s` before the cut `left()` reads, the current task's
    (`left_s`) by default, read again every `RECHECK_S`, and return the ones still running
    then. A `left()` of `math.inf` is no cut, and the wait then ends with the tasks. It
    stops none, and neither does a cancellation of the wait, as with `asyncio.wait`: the
    caller stops what it leaves running."""
    # A task started eagerly may be done already, cut or not.
    pending = {task for task in tasks if not task.done()}
    while pending and (wait := left() - reserve_s) > 0:
        timeout = None if wait == math.inf else min(wait, RECHECK_S)
        _, pending = await asyncio.wait(pending, timeout=timeout)
    return pending

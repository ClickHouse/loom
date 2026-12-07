"""Where a pass waits: the await chain of every task that runs for one pass.

A pass cancelled at its deadline names only the deadline. The tasks still running then
are the evidence of what it waited on: the supervisor logs each one's chain of awaits
just before it cancels them. A pass's tasks are the supervisor's own and every task
started under it (gather, TaskGroup, create_task), which inherit its pass context.

A chain ends at the last coroutine frame Python links to: the one awaiting a future (an
event, a lock, a sleep, a socket read, another task, a thread hand-off by `to_thread`), or
entering or stepping an async generator or `asynccontextmanager`, whose own frame is not
reachable from the coroutine awaiting it.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import Any

from server.workers import pass_context

_MAX_DEPTH = 64  # the innermost frames are kept: they name what the task waits on
_MAX_TASKS = 32  # the supervisor's task, then the others by name


def await_chain(task: asyncio.Task[Any]) -> list[str]:
    """`path:line function` of each coroutine `task` is suspended in, outermost first.
    A chain deeper than `_MAX_DEPTH` keeps its innermost frames after a marker of how
    many outer ones it left out."""
    out: deque[str] = deque(maxlen=_MAX_DEPTH)
    seen = 0
    aw: Any = task.get_coro()
    while aw is not None:
        frame = getattr(aw, "cr_frame", None) or getattr(aw, "gi_frame", None)
        if frame is None:
            break
        code = frame.f_code
        out.append(f"{code.co_filename}:{frame.f_lineno} {code.co_qualname}")
        seen += 1
        aw = getattr(aw, "cr_await", None) or getattr(aw, "gi_yieldfrom", None)
    cut = [f"... {seen - len(out)} outer frames"] if seen > len(out) else []
    return [*cut, *out]


def pass_waits(
    ctx: pass_context.PassContext, first: asyncio.Task[Any] | None
) -> tuple[list[str], int]:
    """One line per running task of the pass `ctx` names, `first` (the supervisor's task)
    first, each the task's name and its await chain; and how many tasks past
    `_MAX_TASKS` it leaves out."""
    mine = sorted(
        (
            t
            for t in asyncio.all_tasks()
            if not t.done() and pass_context.of(t.get_context()) is ctx
        ),
        key=lambda t: (t is not first, t.get_name()),
    )
    lines = [f"{t.get_name()}: {' -> '.join(await_chain(t))}" for t in mine[:_MAX_TASKS]]
    return lines, max(0, len(mine) - _MAX_TASKS)

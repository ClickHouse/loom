"""Where a pass waits: the await chain of every task that runs for one pass.

A pass cancelled at its deadline names only the deadline. The tasks still running then
are the evidence of what it waited on: the supervisor logs each one's chain of awaits
just before it cancels them. A pass's tasks are the supervisor's own and every task
started under it (gather, TaskGroup, create_task), which inherit its pass context.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.workers import pass_context

_MAX_DEPTH = 64  # a deeper chain is cut; its innermost frames are what matter
_MAX_TASKS = 32  # a pass that fans out wider is summarized by its first tasks


def _frame_of(aw: Any) -> Any:
    return (
        getattr(aw, "cr_frame", None)
        or getattr(aw, "gi_frame", None)
        or getattr(aw, "ag_frame", None)
    )


def _inner(aw: Any) -> Any:
    return (
        getattr(aw, "cr_await", None)
        or getattr(aw, "gi_yieldfrom", None)
        or getattr(aw, "ag_await", None)
    )


def await_chain(task: asyncio.Task[Any]) -> list[str]:
    """`path:line function` of each coroutine `task` is suspended in, outermost first,
    and what the innermost one awaits when it is not a coroutine (a future, a lock's
    waiter)."""
    out: list[str] = []
    aw: Any = task.get_coro()
    while aw is not None and len(out) < _MAX_DEPTH:
        frame = _frame_of(aw)
        if frame is None:
            out.append(f"awaits {type(aw).__name__}")
            break
        code = frame.f_code
        out.append(f"{code.co_filename}:{frame.f_lineno} {code.co_qualname}")
        aw = _inner(aw)
    return out


def pass_waits(ctx: pass_context.PassContext | None) -> list[str]:
    """One line per running task of the pass `ctx` names: its name and await chain."""
    if ctx is None:
        return []
    mine = [
        t for t in asyncio.all_tasks() if not t.done() and pass_context.of(t.get_context()) is ctx
    ]
    lines = [f"{t.get_name()}: {' -> '.join(await_chain(t))}" for t in mine[:_MAX_TASKS]]
    if len(mine) > _MAX_TASKS:
        lines.append(f"... and {len(mine) - _MAX_TASKS} more tasks")
    return lines

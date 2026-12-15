"""One task per key at a time in a process: callers that ask for a key while its task runs
share that task's answer instead of sending the same read again."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Hashable
from contextvars import Context
from typing import Any, cast

# The task running for each key; an entry leaves when its task ends.
_running: dict[Hashable, asyncio.Future[Any]] = {}


async def single_flight[T](
    key: Hashable,
    make: Callable[[], Coroutine[Any, Any, T]],
    *,
    context: Context | None = None,
) -> T:
    """The answer of `make()`, run as a task in `context` (a copy of the caller's by
    default), or of the task already running for `key`. Nothing is kept past the task.

    Every caller, the first included, waits through `shield`: a caller that stops waiting
    (a request whose deadline passed) does not cancel the task the others share."""
    running = _running.get(key)
    if running is None or running.done() or running.get_loop() is not asyncio.get_running_loop():
        running = asyncio.get_running_loop().create_task(make(), context=context)
        _running[key] = running
        running.add_done_callback(lambda task: _finished(key, task))
    return cast(T, await asyncio.shield(running))


def _finished(key: Hashable, task: asyncio.Future[Any]) -> None:
    if _running.get(key) is task:
        del _running[key]
    if not task.cancelled():
        task.exception()  # retrieved: a task every caller left must not log "never retrieved"

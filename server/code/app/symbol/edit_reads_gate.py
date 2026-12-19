"""Read many items of one edit-context batch at most `EDIT_CONTEXT_MAX_NAMES` at a time."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

from server.code.api.models_symbol import EDIT_CONTEXT_MAX_NAMES


async def gather_edit_reads[T, R](
    items: Sequence[T],
    read: Callable[[T], Awaitable[R]],
    first_raised: type[BaseException] = Exception,
) -> list[R]:
    """`read` of each item in order, at most `EDIT_CONTEXT_MAX_NAMES` at once. A failed
    read cancels the running ones and those still queued, and its error is raised with its
    own cause: the first of type `first_raised` if one failed so, else the first. A cancel
    of the caller takes precedence over a failed read once every child has stopped."""
    if not items:
        return []
    gate = asyncio.Semaphore(EDIT_CONTEXT_MAX_NAMES)
    stopping = False

    async def gated(item: T) -> R:
        nonlocal stopping
        async with gate:
            if stopping:
                raise asyncio.CancelledError
            try:
                return await read(item)
            except BaseException:
                stopping = True
                raise

    # Manage the batch tasks directly: an aborting asyncio.TaskGroup drops a cancel that
    # lands while siblings stop and on Python 3.12 leaves the caller's cancelling() raised.
    tasks = [asyncio.create_task(gated(item)) for item in items]
    pending: set[asyncio.Task[R]] = set(tasks)
    recorded: set[asyncio.Task[R]] = set()
    errors: list[BaseException] = []
    cancelled: asyncio.CancelledError | None = None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_EXCEPTION)
            for task in tasks:
                if (
                    task in done
                    and not task.cancelled()
                    and (error := task.exception()) is not None
                ):
                    recorded.add(task)
                    errors.append(error)
            if errors:
                break
    except asyncio.CancelledError as exc:
        cancelled = exc
    finally:
        stopping = True
        for task in pending:
            task.cancel()
        while pending:
            try:
                _, pending = await asyncio.wait(pending)
            except asyncio.CancelledError as exc:
                cancelled = exc
        for task in tasks:
            if (
                task not in recorded
                and not task.cancelled()
                and (error := task.exception()) is not None
            ):
                errors.append(error)

    if cancelled is not None:
        raise cancelled
    if errors:
        base = [x for x in errors if not isinstance(x, Exception)]
        if base:
            raise base[0]
        preferred = [x for x in errors if isinstance(x, first_raised)]
        raise (preferred or errors)[0]
    return [task.result() for task in tasks]

"""Writes a cancelled request must still finish, held until done; shutdown drains them
before the ClickHouse client goes. A thread step is waited for by its caller."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import sys
import threading
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import anyio

from server.core.background import TaskSet

_running = TaskSet()


async def shielded[T](write: Coroutine[Any, Any, T], *, name: str) -> T:
    """Run `write` to its end even when the request awaiting it is cancelled,
    again and again (anyio repeats a cancellation), and return what it returns:
    the task is held here and the wait for it is shielded."""
    return await asyncio.shield(_running.spawn(write, name=name))


def held[T](write: Coroutine[Any, Any, T], *, name: str) -> asyncio.Task[T]:
    """Start `write` as a task held here until it is done, which the drain waits for, and
    return it: the caller bounds its own wait for it and may cancel it without waiting
    for it to unwind."""
    return _running.spawn(write, name=name)


async def to_its_end[T](write: Coroutine[Any, Any, T], *, name: str) -> T:
    """`shielded`, and the caller waits for the end too: a cancellation, however often it
    comes, is raised only once `write` has finished (from its error, when it failed), so
    whatever the caller holds (a claim) is held until then."""
    return await _waited(_running.spawn(write, name=name))


async def in_thread[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """`fn(*args, **kwargs)` in a thread, with the caller's context, waited for as
    `to_its_end` waits: a thread cannot be stopped, so no cleanup then removes files it is
    still writing. The step is a future, not a task, so the cancel a loop's shutdown sends
    every task leaves it running too."""
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await _waited(asyncio.get_running_loop().run_in_executor(None, call))


@asynccontextmanager
async def stopped_at_exit(step: asyncio.Future[Any], stop: threading.Event) -> AsyncIterator[None]:
    """However the block ends, `stop` turns true and the thread step `step` is waited for,
    shielded, so what the caller holds (a lease, a claim) is held until the thread is done.
    `step` is a task over `in_thread`, whose wait outlasts a cancel, so a cancelled step's
    thread is done too.
    The step's error is retrieved, since a block cut off (a lease or claim lost) leaves it
    no caller; a step a loop's shutdown cancelled has none to retrieve."""
    try:
        yield
    finally:
        stop.set()
        if not step.done():
            with anyio.CancelScope(shield=True):
                await asyncio.wait({step})
        if not step.cancelled():
            step.exception()


async def _waited[T](step: asyncio.Future[T]) -> T:
    try:
        return await asyncio.shield(step)
    except asyncio.CancelledError as e:
        if step.done():  # `step` ended (or was cancelled itself): the cancel goes on
            raise
        cancelled = e
    # anyio cancels again at every await of a cancelled scope: shielded from it, the wait
    # is woken only by the step's end (or by a one-off asyncio cancel, absorbed).
    with anyio.CancelScope(shield=True):
        while not step.done():
            try:
                await asyncio.wait({step})
            except asyncio.CancelledError:
                continue
    try:
        step.result()
    except BaseException as err:  # the cancel is the answer; the step's error its cause
        raise cancelled from err
    raise cancelled


async def finish_cleanup[T](write: Coroutine[Any, Any, T], *, name: str) -> T:
    """Finish cleanup before propagating a cancellation already being handled."""
    original = sys.exception()
    try:
        return await to_its_end(write, name=name)
    except BaseException as error:  # keep the first cancellation; attach cleanup failures
        if isinstance(original, asyncio.CancelledError) and error is not original:
            raise original from error
        raise


@contextmanager
def drain_waits_for(name: str) -> Iterator[None]:
    """The drain waits for the block as for a shielded write: a request whose write starts
    only once something it awaits first has ended (its claims' release) would otherwise be
    found with no write running yet."""
    ended = asyncio.Event()
    _running.spawn(ended.wait(), name=name)
    try:
        yield
    finally:
        ended.set()


async def drain(timeout_s: float = 5.0) -> list[str]:
    """Wait for the shielded writes still running, and for those they start meanwhile, at
    most `timeout_s` in all; returns the names of those left running."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while live := [t for t in _running if not t.done()]:
        left = deadline - loop.time()
        if left <= 0:
            return sorted(t.get_name() for t in live)
        await asyncio.wait(live, timeout=left)
    return []

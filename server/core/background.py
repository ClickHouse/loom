"""Long-lived background tasks start with an empty context.

`asyncio.create_task` copies the caller's `contextvars` into the new task.
That is right for a per-request fire-and-forget write — the exposure or
trace row should carry the request's tag — and wrong for a drain loop,
flusher or worker that a request happens to start and that then lives for
the process: every write it makes for the next hour carries that one
request's `log_comment`, request id and auth context.

`detached_task` is `create_task` with a fresh `contextvars.Context()`, so a task started
this way belongs to the process, not to the request that happened to start it. One with
`keep_keys` is a write the request moves off its path: it starts with the request's tenant
key and ClickHouse quota key (`callers_keys`) and nothing else, so its statements count in
the pools' tenant reserve where the request's own do, and against the request's quota
unless the write sends none (`server.core.ch.without_quota_key`). A deferred
task keeps the request's context but not its ClickHouse `best_effort()`, `bulk_share()` or
`stops_when_cut()` block (`server.core.ch.shared_context`): it outlives the block, so it
takes neither the block's slots nor a `best_effort()` block's deadline. It does keep the
request's scan slot account (`server.core.scan_slots`): its reads are the request's work and
count where the request's own do, while a load other requests join (`shared_load_context`,
`server.core.ch.shared_work`) counts on none. Nor does it wait for Postgres as the request
does (`server.core.pg.leave_request`): it runs after the response, where a short wait would
only fail work nobody retries. A scan slot claim it sends while its search runs waits as the
search does, and one sent after the search answered waits as the task does. Nor is it inside
the memory refusal fence block that started it
(`server.core.lease_writes.leave_refusal_block`): that block never waits for it, so it may
take refusal fences of its own.

The event loop keeps only a weak reference to a task, so a fire-and-forget
task nobody holds can be collected mid-flight. `TaskSet.spawn` holds each task
until it is done; iterating a `TaskSet` yields the tasks still pending, for a
drain on shutdown or in a test.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import math
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from typing import Any, Literal, cast, overload

_registered_tasks: set[asyncio.Task[Any]] = set()
_buffer_drainers: dict[str, Callable[[], Awaitable[None]]] = {}


def register_buffer_drainer(name: str, drain: Callable[[], Awaitable[None]]) -> None:
    """Composition roots register explicit buffered-write flushes before admission."""
    _buffer_drainers[name] = drain


async def flush_registered_buffers() -> bool:
    """Missing composition is unknown, not a successfully drained buffer census."""
    if not _buffer_drainers:
        return False
    for drain in tuple(_buffer_drainers.values()):
        await drain()
    return True


def register_deferred_task[T](task: asyncio.Task[T]) -> asyncio.Task[T]:
    """Include an existing finite task in model-transition drains, without changing it."""
    if task not in _registered_tasks:
        _registered_tasks.add(task)
        task.add_done_callback(_registered_tasks.discard)
    return task


def create_deferred_task[T](
    coro: Coroutine[Any, Any, T], *, name: str | None = None
) -> asyncio.Task[T]:
    """A finite child of a request/pass, visible after its parent returns."""
    return register_deferred_task(asyncio.create_task(coro, name=name, context=outside_request()))


def detached_task[T](
    coro: Coroutine[Any, Any, T], *, name: str, keep_keys: bool = False
) -> asyncio.Task[T]:
    """Schedule `coro` on the running loop with an empty context: no query
    tag, no request id, no auth, no capture level inherited from the caller.
    For a task that belongs to no request: a process-lifetime loop, or a read shared by
    every caller. A per-request write is `create_deferred_task` or `TaskSet.spawn`, which
    keep the request's context outside a best-effort block (a bare `create_task` would keep
    the block too). `keep_keys`: the context holds the caller's tenant and quota keys
    (`callers_keys`), for a write a request moves off its path."""
    context = callers_keys() if keep_keys else contextvars.Context()
    return asyncio.get_running_loop().create_task(coro, name=name, context=context)


def callers_keys() -> contextvars.Context:
    """An empty context but for the caller's tenant key (`server.core.tenant_pool`) and
    ClickHouse quota key, taken now: a task started in it counts in the pools' tenant
    reserve under the caller's org and against the caller's quota, whenever it runs."""
    # Imported here: ch imports this module, and tenant_pool loads the settings.
    from server.core import tenant_pool
    from server.core.ch import quota_key_var

    ctx = contextvars.Context()
    ctx.run(tenant_pool.set_key, tenant_pool.current_key())
    ctx.run(quota_key_var.set, quota_key_var.get())
    return ctx


def outside_request() -> contextvars.Context:
    """The context a deferred task starts in (module docstring): it keeps the request's cut
    and its scan slot account. `shared_load_context` is the same context without either."""
    # Imported here: scan_slots imports this module.
    from server.core import scan_slots

    ctx = _left_request()
    # The task's reads are its request's work: they count on the request's scan slots.
    ctx.run(scan_slots.ACCOUNT.set, scan_slots.ACCOUNT.get())
    return ctx


def shared_load_context() -> contextvars.Context:
    """The context of a load whose answer every caller takes, such as a single-flight read
    kept in a process-wide cache: outside the request as a deferred task is, and without
    its cut or its scan slot account, so no request's refusal, Postgres wait or cut fails
    it for every caller."""
    # Imported here: cut_deadline imports this module.
    from server.core import cut_deadline

    return cut_deadline.leave_cuts(_left_request())


def _left_request() -> contextvars.Context:
    """The current context without the request's ClickHouse block or scan slot account
    (`server.core.ch.shared_context`), its Postgres wait or its refusal fence block."""
    # Imported here: ch loads the driver, pg imports this module, and lease_writes imports
    # leases, which imports this module.
    from server.core import lease_writes, pg
    from server.core.ch import shared_context

    return lease_writes.leave_refusal_block(pg.leave_request(shared_context()))


async def gather_or_cancel[T](*aws: Awaitable[T]) -> list[T]:
    """`asyncio.gather`, except that the first awaitable to raise cancels the
    others, and its error (unwrapped, unlike a TaskGroup's) escapes only once
    they have stopped: no sibling outlives the caller's scope."""
    tasks = [asyncio.ensure_future(a) for a in aws]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def gather_pair_or_cancel[A, B](first: Awaitable[A], second: Awaitable[B]) -> tuple[A, B]:
    """`gather_or_cancel` of two awaitables, each result typed as its own awaitable's."""
    one, two = await gather_or_cancel(first, second)
    return cast(A, one), cast(B, two)


async def eager_gather(coros: Iterable[Coroutine[Any, Any, object]]) -> None:
    """Await every coroutine of `coros` as a task that runs to its first wait before this
    waits, so a cut already due still reaches each one there (a plain gather's task is
    cancelled before its first line). Once every one has ended, the first failure in `coros`
    order is raised; a cut of the caller raises its cancellation instead."""
    loop = asyncio.get_running_loop()
    tasks = [asyncio.eager_task_factory(loop, coro) for coro in coros]
    for ended in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(ended, BaseException):
            raise ended


async def read_beside[T, S](
    base: Awaitable[T], side: Coroutine[Any, Any, S], *, name: str
) -> tuple[T, S]:
    """`base`'s answer and `side`'s, `side` read as a task beside it. A failure of `base`,
    its cancellation included, cancels `side`, waits for it to stop (its cleanup task named
    `name`) and propagates."""
    from server.core.shielded import to_its_end  # it imports this module

    extra = asyncio.create_task(side)

    async def stopped() -> None:
        await asyncio.gather(extra, return_exceptions=True)

    try:
        found = await base
    except BaseException:
        extra.cancel()
        try:
            await to_its_end(stopped(), name=name)
        except asyncio.CancelledError:
            pass  # Preserve the base read's first failure after its sibling stops.
        raise
    return found, await extra


class _NotStarted(Exception):
    """An awaitable `bounded_gather` did not start, since another of its awaitables had
    failed."""


@overload
async def bounded_gather[T](
    limit: int | asyncio.Semaphore,
    aws: Iterable[Awaitable[T]],
    *,
    return_exceptions: Literal[False] = False,
) -> list[T]: ...
@overload
async def bounded_gather[T](
    limit: int | asyncio.Semaphore, aws: Iterable[Awaitable[T]], *, return_exceptions: Literal[True]
) -> list[T | BaseException]: ...
async def bounded_gather[T](
    limit: int | asyncio.Semaphore, aws: Iterable[Awaitable[T]], *, return_exceptions: bool = False
) -> list[T] | list[T | BaseException]:
    """The results of `aws` in order, with at most `limit` of them awaited at once, or, for
    a semaphore, each awaited holding one of its slots, which other work can share. With
    `return_exceptions`, each failure is its awaitable's result; without, the first
    failure, a BaseException such as a stopped pass's included, cancels the others and
    escapes once they have stopped (`gather_or_cancel`). No awaitable starts after that
    failure: neither one waiting for a slot nor one whose task had not yet run its first
    step, even with a slot free. Every coroutine of `aws` that never started (one of
    those, one cancelled while it waits for a slot, or one whose task was cancelled
    before its first step) is closed once the gather ends, so it does not warn that it
    was never awaited."""
    gate = limit if isinstance(limit, asyncio.Semaphore) else asyncio.Semaphore(limit)
    failed = False

    async def one(aw: Awaitable[T]) -> T:
        nonlocal failed
        async with gate:
            if failed:
                raise _NotStarted
            try:
                return await aw
            except BaseException:
                # Set before the slot is released, so the waiter it wakes sees it; that
                # waiter's error comes after the failure's, which is the one raised.
                if not return_exceptions:
                    failed = True
                raise

    awaitables = list(aws)
    try:
        runs = [one(aw) for aw in awaitables]
        if return_exceptions:
            return await asyncio.gather(*runs, return_exceptions=True)
        return await gather_or_cancel(*runs)
    finally:
        close_unstarted(awaitables)


def close_unstarted(awaitables: Iterable[object]) -> None:
    """Close each coroutine of `awaitables` that never started, so it does not warn that it
    was never awaited. Only those: a started coroutine belongs to the task awaiting it."""
    for aw in awaitables:
        if inspect.iscoroutine(aw) and inspect.getcoroutinestate(aw) == inspect.CORO_CREATED:
            aw.close()


def retrieve_task(task: asyncio.Task[Any]) -> None:
    """Take a finished task's outcome, so an error nobody awaits is not reported as never
    retrieved. A done callback."""
    if not task.cancelled():
        task.exception()


class TaskSet:
    """Strong references to fire-and-forget tasks until each is done."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    def spawn[T](
        self,
        coro: Coroutine[Any, Any, T],
        *,
        name: str,
        detached: bool = False,
        keep_keys: bool = False,
    ) -> asyncio.Task[T]:
        """Schedule `coro` on the running loop (`detached`: with an empty context;
        `keep_keys`: with only the caller's tenant and quota keys; see `detached_task`) and
        hold it until it is done. Raises RuntimeError without a running loop, like
        `create_task`."""
        if detached or keep_keys:
            t = detached_task(coro, name=name, keep_keys=keep_keys)
        else:
            t = asyncio.get_running_loop().create_task(coro, name=name, context=outside_request())
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        # Keep the task visible even if its short-lived TaskSet owner is collected.
        register_deferred_task(t)
        return t

    def __iter__(self) -> Iterator[asyncio.Task[Any]]:
        return iter(list(self._tasks))

    def __len__(self) -> int:
        return len(self._tasks)


async def drain_task_sets(*, timeout_s: float) -> bool:
    """Wait for registered deferred tasks and their registered descendants.

    Producers must already be stopped. False means tasks remain (including work
    on another event loop), never permission to proceed. Timeout and cancellation
    do not cancel the work being drained. A task failure can be quiescent without
    being a successful write: this proves completion, not durability. Untracked
    tasks, timers, buffered writes and server-side queries require separate checks.
    """
    if not math.isfinite(timeout_s) or timeout_s < 0:
        raise ValueError("Deferred drain timeout must be finite and nonnegative")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    # A task can already be done while its callbacks are still queued. Give
    # those callbacks a turn to register descendants before the first census,
    # including a nonblocking (zero-timeout) activation check.
    await asyncio.sleep(0)
    while True:
        pending = {task for task in _registered_tasks if not task.done()}
        if not pending:
            return True
        if asyncio.current_task() in pending:
            raise RuntimeError("Cannot drain task sets from a tracked task")
        if any(task.get_loop() is not loop for task in pending):
            return False
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        _, still_pending = await asyncio.wait(pending, timeout=remaining)
        if still_pending:
            return False
        # Include descendants spawned by completion callbacks as well as by the
        # coroutine body. Every such task must use a registered TaskSet too.
        await asyncio.sleep(0)


__all__ = ["TaskSet", "detached_task", "drain_task_sets", "register_deferred_task"]

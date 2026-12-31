"""`TaskSet.spawn` holds a fire-and-forget task until it is done, and a
detached spawn starts with an empty context."""

from __future__ import annotations

import asyncio
import contextvars

import pytest

from server.core.background import TaskSet

_tag: contextvars.ContextVar[str] = contextvars.ContextVar("tag", default="")


@pytest.mark.asyncio
async def test_tasks_are_held_until_done_and_iterable_for_a_drain() -> None:
    ts = TaskSet()
    gate = asyncio.Event()

    async def _wait() -> int:
        await gate.wait()
        return 1

    t = ts.spawn(_wait(), name="t")
    assert len(ts) == 1 and list(ts) == [t]
    gate.set()
    assert await asyncio.gather(*ts) == [1]
    await asyncio.sleep(0)
    assert len(ts) == 0 and not ts


@pytest.mark.asyncio
async def test_detached_spawn_does_not_inherit_the_callers_context() -> None:
    ts = TaskSet()
    _tag.set("request-1")

    async def _read() -> str:
        return _tag.get()

    assert await ts.spawn(_read(), name="inherits") == "request-1"
    assert await ts.spawn(_read(), name="detached", detached=True) == ""


@pytest.mark.asyncio
async def test_a_spawn_that_keeps_keys_keeps_the_callers_two_keys_alone() -> None:
    """`keep_keys` detaches the task, keeping the two keys alone, taken when it is spawned:
    a key the caller takes after does not reach it."""
    from server.core import tenant_pool
    from server.core.ch import current_query_tag, quota_key_var, set_query_tag, set_quota_key

    async def _read() -> tuple[str, str, str, str]:
        await asyncio.sleep(0)
        return _tag.get(), current_query_tag(), tenant_pool.current_key(), quota_key_var.get()

    async def request() -> list[tuple[str, str, str, str]]:
        _tag.set("request-1")
        set_query_tag("memory.set req-1")
        tenant_pool.set_key("o")
        set_quota_key("o:alice")
        ts = TaskSet()
        kept = ts.spawn(_read(), name="kept", keep_keys=True)
        bare = ts.spawn(_read(), name="bare", detached=True)
        tenant_pool.set_key("other")
        return [await kept, await bare]

    assert await asyncio.create_task(request()) == [("", "", "o", "o:alice"), ("", "", "-", "")]


def test_spawn_without_a_loop_raises_and_holds_nothing() -> None:
    ts = TaskSet()

    async def _noop() -> None:
        return None

    coro = _noop()
    with pytest.raises(RuntimeError):
        ts.spawn(coro, name="x")
    coro.close()
    assert len(ts) == 0

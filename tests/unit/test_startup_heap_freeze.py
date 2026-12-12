"""Startup ends with `gc.collect()` then `gc.freeze()` in the serving process and in the
workers child, so a full collection walks only what requests and passes allocate."""

from __future__ import annotations

import asyncio
import gc
import os
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from server import boot


@pytest.fixture
def unfrozen() -> Iterator[int]:
    """The freeze is process state: each test starts and ends with none. A full
    collection puts the interpreter's immortal objects in the permanent generation, so
    the count after one is the baseline a freeze adds to."""
    gc.unfreeze()
    gc.collect()
    yield gc.get_freeze_count()
    gc.unfreeze()


def test_the_freeze_collects_first_so_no_garbage_is_kept(unfrozen: int) -> None:
    class Node:
        pass

    node = Node()
    node.self = node  # type: ignore[attr-defined]  # a cycle only the collector frees
    gone = weakref.ref(node)
    gc.disable()
    try:
        del node
        boot.freeze_startup_heap()
    finally:
        gc.enable()
    assert gone() is None
    assert gc.get_freeze_count() > unfrozen


async def test_the_app_freezes_the_heap_once_its_startup_ends(monkeypatch, unfrozen: int) -> None:
    from server import main

    cache: list[list[int]] = []
    counts: list[int] = []

    @asynccontextmanager
    async def startup(_app: object) -> AsyncIterator[None]:
        cache.extend([i] for i in range(1000))
        counts.append(gc.get_freeze_count())
        yield

    @asynccontextmanager
    async def no_source_workers(_routes: object) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(main, "lifespan", startup)
    monkeypatch.setattr(main, "source_worker_runtime", no_source_workers)
    async with main.app.router.lifespan_context(main.app):
        counts.append(gc.get_freeze_count())
    assert counts[0] - unfrozen < len(cache)  # nothing froze while the startup ran
    assert counts[1] - unfrozen >= len(cache)


async def test_the_workers_child_freezes_its_heap_before_its_workers_start(
    monkeypatch, unfrozen: int
) -> None:
    from server import worker_main
    from server.core import ch as ch_mod
    from server.insights.app import provider_barrier
    from server.workers import child

    cache: list[list[int]] = []
    counts: list[int] = []

    class _Ch:
        connected = False

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

    class _Sup:
        def start_all(self) -> None:
            counts.append(gc.get_freeze_count())

        async def stop_all(self, drain_timeout_s: float) -> None:
            return None

    async def _start_services(_ch: object) -> list[asyncio.Task[None]]:
        cache.extend([i] for i in range(1000))
        return []

    monkeypatch.setattr(ch_mod, "get_client", lambda: _Ch())
    monkeypatch.setattr(worker_main, "_start_services", _start_services)
    monkeypatch.setattr(provider_barrier, "register_process", AsyncMock())
    monkeypatch.setattr(provider_barrier, "retire_process", AsyncMock())
    monkeypatch.setattr(worker_main, "get_supervisor", lambda: _Sup())
    monkeypatch.setattr(worker_main, "_drain", AsyncMock())
    monkeypatch.setattr(child, "exit_past_deadline", lambda lease, grace_s: None)
    monkeypatch.setattr(child.leader, "_CURRENT", None)  # _serve sets the child's lease
    lease_r, lease_w = os.pipe()
    alive_r, alive_w = os.pipe()
    serve = asyncio.create_task(worker_main._serve(lease_r, alive_w))
    for _ in range(250):
        if counts or serve.done():
            break
        await asyncio.sleep(0.02)
    os.close(lease_w)  # the parent went: the child stops
    await asyncio.wait_for(serve, timeout=10)
    os.close(alive_r)
    os.close(alive_w)
    assert counts
    assert counts[0] - unfrozen >= len(cache)

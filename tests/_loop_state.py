"""What a test leaves of this process's store clients on an event loop other than the
one the tests share.

Every async test and fixture runs on the session's loop (pyproject.toml); a unit test
may run on a loop of its own, which closes when it ends. `server.core.pg` keeps its
pool and that pool's close and opening per event loop, and `pg.close_pool()` raises
ProcessStopping ("Another event loop still owns Postgres state") while another loop
holds any of them. A test that leaves a pool on its own loop (`asyncio.run`, a private
loop) therefore makes every later close on the shared loop fail, and nothing can close
that pool from there. The ClickHouse client keeps one driver, whose connections belong
to the loop it connected on.

The conftests' guards call `left_on_other_loops` after each test, fail the test it
names anything for, and so stop the failure at the test that left it.
"""

from __future__ import annotations

import asyncio
import sys
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

# Each ClickHouse client's driver and the event loop it connected on.
Connected = weakref.WeakKeyDictionary[Any, tuple[Any, asyncio.AbstractEventLoop]]


@contextmanager
def ch_connects_recorded() -> Iterator[Connected]:
    """Record where each ClickHouse client connects, which the client does not."""
    from server.core.ch import CHClient

    connected: Connected = weakref.WeakKeyDictionary()
    connect = CHClient.connect

    async def recorded(self: CHClient) -> None:
        await connect(self)
        connected[self] = (self._client, asyncio.get_running_loop())

    patch = pytest.MonkeyPatch()
    patch.setattr(CHClient, "connect", recorded)
    try:
        yield connected
    finally:
        patch.undo()


def _named(loop: asyncio.AbstractEventLoop) -> str:
    return "a closed event loop" if loop.is_closed() else "an event loop the tests do not share"


def left_on_other_loops(
    shared: asyncio.AbstractEventLoop, connected: Connected | None = None
) -> list[str]:
    """Name what this process's Postgres pool registry, and the ClickHouse client
    `connected` recorded, hold for an event loop other than `shared`, and forget it,
    so the next test starts without it. Reads only state already in memory."""
    left: list[str] = []
    if pg := sys.modules.get("server.core.pg"):
        held = {
            "a Postgres pool": set(pg._pools),
            "a Postgres pool close in progress": set(pg._closing),
            "a Postgres pool opening in progress": {
                loop for loop, lock in pg._opening.items() if lock.locked()
            },
        }
        for what, loops in held.items():
            left += [f"{what} on {_named(loop)}" for loop in loops if loop is not shared]
        for by_loop in (
            pg._pools,
            pg._closing,
            pg._opening,
            pg._pool_places_by_loop,
            pg._class_places_by_loop,
        ):
            for loop in [loop for loop in by_loop if loop is not shared]:
                by_loop.pop(loop, None)
    if connected is not None and (ch := sys.modules.get("server.core.ch")):
        client = ch.get_client()
        driver, loop = connected.get(client, (None, shared))
        if client._client is not None and client._client is driver and loop is not shared:
            left.append(f"the ClickHouse client connected on {_named(loop)}")
            client._client = None
    return left


def failure(left: list[str]) -> str:
    return (
        "test left store state on an event loop other than the one the tests share: "
        + "; ".join(left)
        + ". Nothing on the shared loop can use or close it, and while a Postgres pool is "
        "held there every pg.close_pool() on the shared loop raises ProcessStopping "
        "('Another event loop still owns Postgres state'). Await the work in an async "
        "test, or close what it opened on its own loop (pg.close_pool(), "
        "get_client().disconnect()). The state is forgotten, so the next test runs without it."
    )

"""Store calls an integration test makes in its own process, against the server's stores.

`stores` connects the process's ClickHouse client and, on leaving, waits for the work a
call left to run after it, as a server's shutdown does (`after_write`, then the intents
and graph projection ends it finished), then disconnects the client and closes the
Postgres pool a call opened on this event loop (under the Postgres authority): such work
still running after the close would open the pool again.
`run` awaits one call inside it on a loop of its own, for a test that is not async. A pool
left on a loop makes the next loop's `pg.close_pool` refuse ("Another event loop still
owns Postgres state"), so every in-process store call of a test goes through one of them,
and the suite closes the pool a test left on the shared loop at its teardown (conftest),
after `drain` under the Postgres authority.

`served` is the server itself in this process, inside `stores`: the real operations,
gates, handlers and request tail over HTTP and MCP. `listening` is that server on a port,
for a client that is another process; such a test starts the client with
`asyncio.create_subprocess_exec`, since a call that blocks the loop blocks the server.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from server.core import pg
from server.core.ch import get_client
from server.memory.app import after_write, graph_write_marks, intent_marks


@contextlib.asynccontextmanager
async def stores() -> AsyncIterator[Any]:
    """This process's ClickHouse client, connected as a server's is."""
    ch = get_client()
    await ch.connect()
    try:
        yield ch
    finally:
        try:
            await drain()
            await ch.disconnect()
        finally:
            if pg.enabled():
                await pg.close_pool()


async def drain() -> None:
    """Wait for the work calls left to run after them, as a server's shutdown does."""
    await after_write.drain()
    await intent_marks.drain()
    await graph_write_marks.drain(timeout_s=5.0)


@contextlib.asynccontextmanager
async def _app(
    monkeypatch: pytest.MonkeyPatch, *, live_hosts: str = "", without: Collection[str] = ()
) -> AsyncIterator[FastAPI]:
    """The real operations, gates, handlers and request tail, over HTTP and MCP, on a
    server that requires a token, in this process, beside this process's ClickHouse
    client; every replica runs this build's migrations. `live_hosts` lists the hosts a
    live source may name, and the ops in `without` have no HTTP route, as on a server that
    predates them."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    if live_hosts:
        monkeypatch.setattr(settings, "live_private_hosts", live_hosts)
    if without:
        kept = [op for op in http_transport.ALL_OPERATIONS if op.name not in without]
        monkeypatch.setattr(http_transport, "ALL_OPERATIONS", kept)

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        mcp_transport.attach(app)
        yield app
    set_current_auth(None)


@contextlib.asynccontextmanager
async def served(
    monkeypatch: pytest.MonkeyPatch, *, live_hosts: str = "", without: Collection[str] = ()
) -> AsyncIterator[httpx.AsyncClient]:
    """A client of `_app`, which takes the same arguments."""
    async with _app(monkeypatch, live_hosts=live_hosts, without=without) as app:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


@contextlib.asynccontextmanager
async def listening(monkeypatch: pytest.MonkeyPatch, **kw: Any) -> AsyncIterator[str]:
    """The base URL of `_app`, which takes the same arguments, on a loopback port the
    kernel picks, for a client that is another process."""
    async with _app(monkeypatch, **kw) as app:
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
        with socket.create_server(("127.0.0.1", 0)) as bound:
            serving = asyncio.create_task(server.serve(sockets=[bound]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:  # noqa: ASYNC110 — uvicorn sets a flag
                        await asyncio.sleep(0.01)
                yield f"http://127.0.0.1:{bound.getsockname()[1]}"
            finally:
                server.should_exit = True
                await serving


def run[T](call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited inside `stores`, on a loop of its own."""

    async def inside() -> T:
        async with stores():
            return await call()

    return asyncio.run(inside())

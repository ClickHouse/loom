"""The Python SDK's client reuses a connection that sat idle for a while, and opens a new
one once it sat idle nearly as long as a server keeps it, which may be closing it."""

from __future__ import annotations

import asyncio

import pytest
from loom.transport import Transport

from tests.unit.clock_fake import ManualClock


@pytest.mark.parametrize(("idle_s", "connections"), [(3.5, 1), (4.5, 2)])
async def test_an_idle_connection_is_reused_only_within_the_idle_limit(
    monkeypatch: pytest.MonkeyPatch, idle_s: float, connections: int
) -> None:
    opened = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal opened
        opened += 1
        try:
            while await reader.readuntil(b"\r\n\r\n"):
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Content-Length: 2\r\n\r\n{}"
                )
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass  # the client closed it
        finally:
            writer.close()

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr("httpcore._async.http11.time", clock)  # the pool's own clock
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = Transport(f"http://127.0.0.1:{port}", api_key="")
    try:
        await transport.request("GET", "/v1/health")
        clock.advance(idle_s)
        await transport.request("GET", "/v1/health")
    finally:
        await transport.close()
        server.close()
    assert opened == connections

"""The Python SDK's client opens a new connection for a call made after the last one sat
idle nearly as long as a server keeps it: the server may be closing that one."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from loom.transport import Transport


@pytest.mark.parametrize(("idle_s", "connections"), [(3.5, 1), (4.5, 2)])
async def test_a_call_after_an_idle_connection_ages_out_opens_another(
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

    skipped = 0.0
    # The pool's own clock, moved on without waiting.
    monkeypatch.setattr(
        "httpcore._async.http11.time", SimpleNamespace(monotonic=lambda: time.monotonic() + skipped)
    )
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    transport = Transport(f"http://127.0.0.1:{port}", api_key="")
    try:
        await transport.request("GET", "/v1/health")
        skipped = idle_s
        await transport.request("GET", "/v1/health")
    finally:
        await transport.close()
        server.close()
    assert opened == connections

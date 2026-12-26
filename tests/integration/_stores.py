"""This process's ClickHouse client, connected as a server's is, for store calls made in
the test's own process. `_in_process` builds on it, and the fault gate's child uses it in
an image without pytest, so this module imports nothing of the test tooling.

On leaving, `stores` waits for the work a call left to run after it, as a server's shutdown
does (`drain`: `after_write`, then the intents and graph projection ends it finished), then
disconnects the client and closes the Postgres pool a call opened on this event loop (under
the Postgres authority): such work still running after the close would open the pool again.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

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

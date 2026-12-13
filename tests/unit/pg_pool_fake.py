"""asyncpg's pool as `server.core.pg._acquire` uses it, with no Postgres behind it."""

from __future__ import annotations

import asyncio


class FakePool:
    """A connect that takes `connect_s` and a release that takes `release_s`, counted."""

    def __init__(self, connect_s: float = 0.0, release_s: float = 0.0) -> None:
        self.connect_s, self.release_s = connect_s, release_s
        self.acquired = 0
        self.released = 0

    async def acquire(self, *, timeout: float) -> object:  # noqa: ASYNC109 — asyncpg's API
        async with asyncio.timeout(timeout):
            await asyncio.sleep(self.connect_s)
        self.acquired += 1
        return object()

    async def release(self, conn: object, *, timeout: float) -> None:  # noqa: ASYNC109
        await asyncio.sleep(self.release_s)
        self.released += 1

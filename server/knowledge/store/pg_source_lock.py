"""The Postgres reader/writer lock of a namespace's source registry (`pg.SOURCES_LOCK_KEY`).

Source writes hold it exclusively for as long as they hold `sources_lease`; a live
source frame holds it shared in its fence transaction while it rereads the source and
hands off its bytes. Postgres queues a new shared request behind a waiting exclusive
one, so a writer waits for the frames already running, never for a stream of new ones.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import asyncpg

from server.core import pg
from server.core.background import TaskSet
from server.core.errors import OverloadedError
from server.settings import settings

# Connections kept past their block (`Hold.keep_s`), referenced until released.
_kept = TaskSet()


class Hold:
    """How long the lock outlasts its block: `keep_s` seconds from the block's exit."""

    def __init__(self) -> None:
        self.keep_s = 0.0


async def _release_after(stack: AsyncExitStack, delay_s: float) -> None:
    try:
        await asyncio.sleep(delay_s)
    finally:
        await stack.aclose()


@asynccontextmanager
async def exclusive(org: str, namespace: str, *, wait_s: float) -> AsyncIterator[Hold]:
    """Hold the lock on a connection of its own for the block, and for `Hold.keep_s`
    after it when the block sets that: a background task keeps the connection, so
    cancelling the block cannot end the lock early. The connection is outside the pool,
    so a write whose body needs pooled connections, or nests a second lease, never
    waits on a pool its own locks fill. Closing the connection ends the session, and
    with it the lock. Opening the connection and its first statement are each bounded as a
    pooled acquire is, on top of `wait_s`."""
    wait_ms = max(1, int(wait_s * 1000))
    hold = Hold()
    async with AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(settings.pg_statement_timeout_ms / 1000):
                conn = await stack.enter_async_context(pg.dedicated())
        except TimeoutError:
            raise pg.PostgresUnavailableError("Postgres did not accept a connection") from None
        try:
            # A server-side bound just past lock_timeout, so lock_timeout decides.
            # The session holds the lock while it idles, so keepalives let Postgres drop it
            # within about a minute if this replica's host disappears.
            await conn.execute(
                "SELECT set_config('lock_timeout', $1, false), "
                "set_config('statement_timeout', $2, false), "
                "set_config('tcp_keepalives_idle', '30', false), "
                "set_config('tcp_keepalives_interval', '10', false), "
                "set_config('tcp_keepalives_count', '3', false)",
                f"{wait_ms}ms",
                f"{wait_ms + 1000}ms",
                # The session has no timeout of its own: a backend that stops answering
                # here must not hold the source lease for as long as TCP takes to notice.
                timeout=settings.pg_statement_timeout_ms / 1000,
            )
            # The client timeout must outlast lock_timeout as well.
            await conn.execute(
                f"SELECT pg_advisory_lock({pg.SOURCES_LOCK_KEY})",
                org,
                namespace,
                timeout=wait_ms / 1000 + 1,
            )
        except asyncpg.LockNotAvailableError:
            raise OverloadedError(
                f"another change to the document sources of {namespace!r} is running; retry"
            ) from None
        except Exception as e:
            # An outage answers 503, as pg.transaction does; anything else as it is.
            if pg.is_outage(e):
                raise pg.PostgresUnavailableError("Postgres did not answer") from e
            raise
        try:
            yield hold
        finally:
            if hold.keep_s > 0:
                kept = stack.pop_all()
                _kept.spawn(_release_after(kept, hold.keep_s), name="source lock hold")

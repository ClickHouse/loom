"""The Postgres reader/writer lock of a namespace's source registry (`pg.SOURCES_LOCK_KEY`).

Source writes hold it exclusively for as long as they hold `sources_lease`; a live
source frame holds it shared in its fence transaction while it rereads the source and
hands off its bytes. Postgres queues a new shared request behind a waiting exclusive
one, so a writer waits for the frames already running, never for a stream of new ones.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import asyncpg

from server.core import pg
from server.core.errors import OverloadedError


@asynccontextmanager
async def exclusive(org: str, namespace: str, *, wait_s: float) -> AsyncIterator[None]:
    """Hold the lock on one pooled connection for the block. Releasing the connection
    ends it: the pool's reset unlocks every advisory lock and resets `lock_timeout`,
    `statement_timeout` and the `tcp_keepalives_*` settings, so a cancelled block leaves
    nothing held. Getting a pooled
    connection can wait up to the pool's own timeout on top of `wait_s`."""
    wait_ms = max(1, int(wait_s * 1000))
    async with pg.connection() as conn:
        try:
            # The pool's statement timeout must not end the wait before lock_timeout does.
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
        yield

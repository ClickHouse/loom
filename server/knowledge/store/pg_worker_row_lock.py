"""Read a source worker authority row FOR SHARE NOWAIT: a row a writer holds refuses at
once instead of waiting."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import asyncpg

if TYPE_CHECKING:
    from asyncpg import Connection, Record


class WorkerRowBusy(Exception):
    """Another transaction holds the worker authority row."""


async def fetchrow_for_share(conn: Connection, query: str, *args: Any) -> Record | None:
    try:
        return await conn.fetchrow(query + " FOR SHARE NOWAIT", *args)
    except asyncpg.LockNotAvailableError:
        raise WorkerRowBusy from None

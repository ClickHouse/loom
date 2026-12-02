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
    """The row, locked until the caller's transaction ends; outside one the lock would
    end with the statement, so that is refused."""
    if not conn.is_in_transaction():
        raise RuntimeError("a worker authority row lock requires an authority transaction")
    try:
        return await conn.fetchrow(query + " FOR SHARE NOWAIT", *args)
    except asyncpg.LockNotAvailableError:
        raise WorkerRowBusy from None

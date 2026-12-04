"""The source worker authority stores' transaction rule, and their FOR SHARE NOWAIT
read: a row a writer holds refuses at once instead of waiting."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import asyncpg

from server.core import pg

if TYPE_CHECKING:
    from asyncpg import Connection, Record


def require_authority_transaction(conn: Connection) -> None:
    """A worker authority write or row lock runs in the caller's Postgres authority
    transaction, which holds its fences and locks until commit."""
    if not pg.enabled() or not conn.is_in_transaction():
        raise RuntimeError("source worker authority requires an authority transaction")


class WorkerRowBusy(Exception):
    """Another transaction holds the worker authority row."""


async def fetchrow_for_share(conn: Connection, query: str, *args: Any) -> Record | None:
    """The row, locked until the caller's transaction ends."""
    require_authority_transaction(conn)
    try:
        return await conn.fetchrow(query + " FOR SHARE NOWAIT", *args)
    except asyncpg.LockNotAvailableError:
        raise WorkerRowBusy from None

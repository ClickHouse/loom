"""Merges of one table paused while an erasure case writes and erases, so the erasure
reads every version a write left, then resumed for the delete the erasure issues."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

from server.core.ch import get_client


@contextlib.asynccontextmanager
async def versions_kept(table: str, org: str) -> AsyncIterator[None]:
    """Merges of `table` paused, so every version a write left is still a row when the
    erasure reads them (a merge keeps only a key's newest). They resume once a delete of
    `org` is pending: a paused table never applies the mutation, which by then covers every
    version the erasure read."""
    ch = get_client()
    resume = f"SYSTEM START MERGES {table}"
    await ch.execute(f"SYSTEM STOP MERGES {table}")

    async def resume_on_the_delete() -> None:
        # Merges resume however the poll ends, or a failed poll would leave the step
        # waiting on a mutation the paused table never applies.
        try:
            while True:
                pending = await ch.query_all(
                    "SELECT 1 FROM system.mutations WHERE database || '.' || table = {t:String}"
                    " AND NOT is_done AND position(command, {org:String}) > 0 LIMIT 1",
                    {"t": table, "org": f"'{org}'"},
                )
                if pending:
                    break
                await asyncio.sleep(0.05)
        finally:
            await ch.execute(resume)

    resumer = asyncio.create_task(resume_on_the_delete())
    try:
        yield
    finally:
        resumer.cancel()
        try:
            with contextlib.suppress(asyncio.CancelledError):
                await resumer  # a poll's own error surfaces here
        finally:
            await ch.execute(resume)

"""The rewrite of an org's content key partition after an erasure deleted keys in it
(storage-authority.md, "Content keys").

A deleted key stays in its partition's dead row until the partition is rewritten, and a
key that can still be read opens the ciphertext the erasure left in freed pages and
backups. `rewrite` runs `pg_repack` on the partition, which copies the live rows to a new
file while writes go on, then swaps it in and drops the old file. Only a copy that
starts after the delete committed leaves the key behind, so a caller waits for one:
the erasures waiting on one partition share the first rewrite that starts after them all
(`loom.content_key_rewrites`). `pg_repack` gives up the swap rather than cancel a session
that holds the table, and still exits 0, so the rewrite is checked by the partition's
file. A rewrite that did not happen raises: the erasure is not done until it has run.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil

from server.core import pg
from server.settings import settings

log = logging.getLogger(__name__)

# Two-key session advisory locks: this class, and the partition number.
_LOCK_CLASS = 0x6C6B7277  # "lkrw"

_PARTITION = (
    "SELECT r FROM generate_series(0, 63) AS r "
    "WHERE satisfies_hash_partition('loom.content_keys'::regclass, 64, r, $1::text)"
)


async def rewrite(org: str) -> None:
    """Rewrite `org`'s key partition with a copy that starts after this call, or wait for
    a caller's that does."""
    async with pg.dedicated(session_class="long") as conn:
        part = await conn.fetchval(_PARTITION, org)
        table = f"loom.content_keys_{part}"
        asked = await conn.fetchval("SELECT clock_timestamp()")
        # Held until the session closes.
        await conn.execute("SELECT pg_advisory_lock($1, $2)", _LOCK_CLASS, part)
        last = await conn.fetchval(
            "SELECT started_at FROM loom.content_key_rewrites WHERE part = $1", part
        )
        if last is not None and last > asked:
            return  # a rewrite that started after the ask finished meanwhile
        started = await conn.fetchval("SELECT clock_timestamp()")
        before = await conn.fetchval("SELECT pg_relation_filenode($1::regclass)", table)
        await _pg_repack(table)
        if await conn.fetchval("SELECT pg_relation_filenode($1::regclass)", table) == before:
            raise RuntimeError(f"pg_repack left {table} as it was (its swap timed out)")
        await conn.execute(
            "INSERT INTO loom.content_key_rewrites (part, started_at) VALUES ($1, $2) "
            "ON CONFLICT (part) DO UPDATE SET started_at = EXCLUDED.started_at",
            part,
            started,
        )
    log.info("content keys: %s rewritten for an erasure of org %s", table, org)


async def _pg_repack(table: str) -> None:
    """`pg_repack` of `table`, connected through `LOOM_PG_DSN` (in the environment, not on
    its command line): it never cancels a session, and needs no superuser where its
    extension is installed."""
    binary = shutil.which("pg_repack")
    if binary is None:
        raise RuntimeError("pg_repack is not installed: an erasure rewrites its key partition")
    proc = await asyncio.create_subprocess_exec(
        binary,
        "--no-superuser-check",
        "--no-kill-backend",
        "--no-order",
        f"--table={table}",
        "--elevel=WARNING",
        env={**os.environ, "PGDATABASE": settings.pg_dsn},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(
            f"pg_repack of {table} exited {proc.returncode}: {err.decode(errors='replace')[-500:]}"
        )

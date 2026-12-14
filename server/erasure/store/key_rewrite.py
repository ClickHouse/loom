"""The rewrite of an org's content key partition after an erasure deleted keys in it
(storage-authority.md, "Content keys").

A deleted key stays in its partition's dead row until the partition is rewritten, and a
key that can still be read opens the ciphertext the erasure left in freed pages and
backups. `rewrite` runs `pg_repack` on the partition, which copies the live rows to a new
file while writes go on, then swaps it in and drops the old file. Only a copy that
starts after the delete committed leaves the key behind, so a caller waits for one:
the erasures waiting on one partition share the first rewrite that starts after them all
(`loom.content_key_rewrites`). `pg_repack` gives up a lock it cannot take within
`--wait-timeout` rather than cancel a session that holds the table, and still exits 0,
so the rewrite is checked by the partition's file. A rewrite that did not happen raises:
the erasure is not done until it has run.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
from typing import Any

from server.core import pg
from server.core.errors import caller_text
from server.settings import settings

log = logging.getLogger(__name__)

# Two-key session advisory locks: this class, and the partition number.
_LOCK_CLASS = 0x6C6B7277  # "lkrw"
# not a setting: the pause between tries for the partition's lock, which is never waited for
_LOCK_RETRY_S = 0.5
# pg_repack's --wait-timeout: every memory read in the cell queues behind each of its
# exclusive lock requests, at its start and at its swap.
_REPACK_WAIT_S = 1  # not a setting: the longest a rewrite may hold back the cell's reads
# not a setting: how long a cut-off pg_repack has to drop its trigger and tables
_CLEANUP_S = 30

_PARTITION = (
    "SELECT r FROM generate_series(0, 63) AS r "
    "WHERE satisfies_hash_partition('loom.content_keys'::regclass, 64, r, $1::text)"
)

# pg_repack's own session lock on a table it repacks, (16185446, the table's oid - 2^31):
# taken, no pg_repack runs on the table.
_TRY_REPACK_LOCK = "SELECT pg_try_advisory_lock(16185446, ($1::bigint - 2147483648)::int)"
_REPACK_UNLOCK = "SELECT pg_advisory_unlock(16185446, ($1::bigint - 2147483648)::int)"

# What a pg_repack of the table with oid $1 makes, and drops only when it ends or is
# interrupted (SIGINT): a run killed outright leaves them.
_LEFT_BEHIND = (
    "SELECT EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = $1::oid "
    "AND tgname = 'repack_trigger') "
    "OR to_regclass('repack.log_' || $1::oid::text) IS NOT NULL "
    "OR to_regclass('repack.table_' || $1::oid::text) IS NOT NULL "
    "OR to_regtype('repack.pk_' || $1::oid::text) IS NOT NULL"
)

# Why this process's rewrites cannot run (`check_pg_repack`), '' when they can.
_unusable = ""


async def rewrite(org: str) -> None:
    """Rewrite `org`'s key partition with a copy that starts after this call, or wait for
    a caller's that does."""
    async with pg.dedicated(session_class="long") as conn:
        part = await conn.fetchval(_PARTITION, org)
        table = f"loom.content_keys_{part}"
        asked = await conn.fetchval("SELECT clock_timestamp()")
        # Tried, never waited on: a session waiting in pg_advisory_lock is a transaction
        # the holder's pg_repack waits for before its swap, and neither would finish.
        # Held until the session closes.
        while True:
            if await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", _LOCK_CLASS, part):
                break
            await asyncio.sleep(_LOCK_RETRY_S)
        last = await conn.fetchval(
            "SELECT started_at FROM loom.content_key_rewrites WHERE part = $1", part
        )
        if last is not None and last > asked:
            return  # a rewrite that started after the ask finished meanwhile
        oid = await conn.fetchval("SELECT $1::regclass::oid", table)
        await _drop_left_behind(conn, table, oid)
        started = await conn.fetchval("SELECT clock_timestamp()")
        before = await conn.fetchval("SELECT pg_relation_filenode($1::regclass)", table)
        await _pg_repack(table)
        if await conn.fetchval("SELECT pg_relation_filenode($1::regclass)", table) == before:
            if await conn.fetchval(_LEFT_BEHIND, oid):
                raise RuntimeError(
                    f"pg_repack left {table} as it was: another run's trigger or tables are on it"
                )
            raise RuntimeError(
                f"pg_repack left {table} as it was: it could not lock the table within "
                f"{_REPACK_WAIT_S} s, at its start or its swap"
            )
        await conn.execute(
            "INSERT INTO loom.content_key_rewrites (part, started_at) VALUES ($1, $2) "
            "ON CONFLICT (part) DO UPDATE SET started_at = EXCLUDED.started_at",
            part,
            started,
        )
    log.info("content keys: %s rewritten for an erasure of org %s", table, org)


async def _drop_left_behind(conn: Any, table: str, oid: int) -> None:
    """Drop the trigger and tables a pg_repack of `table` killed before its cleanup left:
    the next run refuses to start beside them, and the copy and log tables keep every
    key they took, an erased one included. Raises while a pg_repack still runs on it;
    pg_repack's lock, taken here, goes with the session when this raises."""
    if not await conn.fetchval(_TRY_REPACK_LOCK, oid):
        raise RuntimeError(f"a pg_repack of {table} is still running; the step runs again")
    if await conn.fetchval(_LEFT_BEHIND, oid):
        async with conn.transaction():
            # The table first, as pg_repack's cleanup does: a write holds it and then the
            # log table its trigger inserts into.
            await conn.execute(f"SET LOCAL lock_timeout = {_REPACK_WAIT_S * 1000}")
            await conn.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
            await conn.execute(f"DROP TRIGGER IF EXISTS repack_trigger ON {table}")
            await conn.execute(f"DROP TABLE IF EXISTS repack.log_{oid}, repack.table_{oid}")
            await conn.execute(f"DROP TYPE IF EXISTS repack.pk_{oid}")
        log.warning("content keys: dropped what a cut-off pg_repack of %s left", table)
    await conn.fetchval(_REPACK_UNLOCK, oid)


async def _pg_repack(table: str) -> None:
    """`pg_repack` of `table`, connected through `LOOM_PG_DSN` (in the environment, not on
    its command line): it never cancels a session, and needs no superuser where its
    extension is installed. Cut off, it is interrupted and waited for, so it drops what
    it made before the partition's lock goes with the session."""
    binary = shutil.which("pg_repack")
    if binary is None:
        raise RuntimeError("pg_repack is not installed: an erasure rewrites its key partition")
    proc = await asyncio.create_subprocess_exec(
        binary,
        "--no-superuser-check",
        "--no-kill-backend",
        f"--wait-timeout={_REPACK_WAIT_S}",
        "--no-order",
        f"--table={table}",
        "--elevel=WARNING",
        env={**os.environ, "PGDATABASE": settings.pg_dsn},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await proc.communicate()
    except BaseException:
        await _interrupt(proc)
        raise
    if proc.returncode:
        raise RuntimeError(
            f"pg_repack of {table} exited {proc.returncode}: {err.decode(errors='replace')[-500:]}"
        )


async def _interrupt(proc: Any) -> None:
    """Stop a pg_repack the step was cut off in: SIGINT alone makes it drop its trigger and
    tables. One that does not end in time is killed, and the next rewrite drops them."""
    if proc.returncode is not None:
        return
    proc.send_signal(signal.SIGINT)
    try:
        await asyncio.wait_for(proc.wait(), _CLEANUP_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()


async def check_pg_repack() -> str:
    """At boot under the Postgres authority: why an erasure's rewrite would fail here, ''
    when it would not. pg_repack runs only where its client's version is the database's
    library and extension version, which the role must be allowed to read."""
    global _unusable
    _unusable = await _pg_repack_problem()
    if _unusable:
        log.error("content keys: an erasure cannot rewrite its key partition: %s", _unusable)
    return _unusable


def unusable() -> str:
    """What `check_pg_repack` found at boot, for `/v1/health`."""
    return _unusable


async def _pg_repack_problem() -> str:
    binary = shutil.which("pg_repack")
    if binary is None:
        return "pg_repack is not on the PATH"
    proc = await asyncio.create_subprocess_exec(
        binary, "--version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    out, _ = await proc.communicate()
    client = out.decode(errors="replace").strip()
    try:
        row = await pg.fetchrow("SELECT repack.version() AS lib, repack.version_sql() AS sql")
    except Exception as e:  # noqa: BLE001 — a missing extension or grant is the answer
        log.error("content keys: the database's pg_repack extension cannot be read: %s", e)
        return f"the database's pg_repack extension cannot be read ({caller_text(e)})"
    if row["lib"] != client or row["sql"] != client:
        return f"the client is {client}, the database's extension {row['lib']} ({row['sql']})"
    return ""

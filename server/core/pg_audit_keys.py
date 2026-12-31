"""The audit key's statements under the Postgres authority (`server.core.audit_keys`).

`loom.audit_keys` has one row per kid. Every process reads the whole table on its refresh.
A rotation inserts a row and retires the earlier ones in one transaction, which waits for
the lock every `ensure` takes; a key past its grace has its private half blanked in place,
so no earlier copy of it remains. The upgrade's boot copies ClickHouse's rows in. Times come
from the Postgres clock and reach the caller as naive UTC, as ClickHouse's do."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core import pg
from server.core.datetimes import as_aware_utc, to_naive_utc

log = logging.getLogger(__name__)

_TIMES = ("created_at", "activate_at", "retired_at", "server_now")
_COLUMNS: Final = "kid, algorithm, sealed_private, public_key, created_at, activate_at, retired_at"
# Every row as `audit_keys` reads it, with the Postgres clock as server_now.
READ_SQL: Final = (
    f"SELECT {_COLUMNS}, clock_timestamp() AS server_now FROM loom.audit_keys "
    "ORDER BY activate_at, kid"
)
# The Postgres clock alone: for a read of an empty table, whose rows carry none, and the
# time a rotation stamps.
CLOCK_SQL: Final = "SELECT clock_timestamp()"
# One `ensure` or rotation at a time across the deployment, for its transaction: an `ensure`
# skips while another holds it, a rotation waits for it.
_LOCK_KEY: Final = "hashtextextended('loom.audit_keys', 0)"
_LOCK: Final = f"SELECT pg_try_advisory_xact_lock({_LOCK_KEY})"
_WAIT_LOCK: Final = f"SELECT pg_advisory_xact_lock({_LOCK_KEY})"


def _naive(row: Any) -> dict[str, Any]:
    """A row with its times as naive UTC, which the audit key compares with its own clock."""
    out = dict(row)
    for name in _TIMES:
        if isinstance(out.get(name), datetime):
            out[name] = to_naive_utc(out[name])
    return out


async def rows(conn: Any = None) -> list[dict[str, Any]]:
    """Every row, on `conn` or else a pooled connection."""
    found = await (pg.fetch(READ_SQL) if conn is None else conn.fetch(READ_SQL))
    return [_naive(r) for r in found]


async def clock(conn: Any = None) -> datetime:
    """The Postgres clock as naive UTC, on `conn` or else a pooled connection."""
    at: datetime = await (pg.fetchval(CLOCK_SQL) if conn is None else conn.fetchval(CLOCK_SQL))
    return to_naive_utc(at)


async def lock(conn: Any) -> bool:
    """Take the deployment's audit key lock for `conn`'s transaction without waiting; False
    while another transaction holds it."""
    return bool(await conn.fetchval(_LOCK))


async def insert(row: dict[str, Any], conn: Any = None) -> None:
    """A new key."""
    args = (
        row["kid"],
        row["algorithm"],
        row["sealed_private"],
        row["public_key"],
        as_aware_utc(row["created_at"]),
        as_aware_utc(row["activate_at"]),
        as_aware_utc(row["retired_at"]),
    )
    sql = f"INSERT INTO loom.audit_keys ({_COLUMNS}) VALUES ($1, $2, $3, $4, $5, $6, $7)"
    await (pg.execute(sql, *args) if conn is None else conn.execute(sql, *args))


async def rotate(row: dict[str, Any]) -> None:
    """Insert the new key `row` and retire every other unretired key when it activates, in
    one transaction that waits for the deployment's lock first: a key another rotation or
    the first `ensure` inserts and has not committed is one this transaction's retire does
    not see, and would stay unretired."""
    async with pg.transaction() as conn:
        await conn.execute(_WAIT_LOCK)
        await insert(row, conn)
        await retire(row["kid"], row["activate_at"], conn)


async def retire(keep: str, at: datetime, conn: Any) -> None:
    """Every unretired key but `keep` retires at `at`."""
    await conn.execute(
        "UPDATE loom.audit_keys SET retired_at = $2 WHERE retired_at IS NULL AND kid <> $1",
        keep,
        as_aware_utc(at),
    )


async def blank(kids: Sequence[str], conn: Any) -> None:
    """Blank the private half of each of `kids` in place."""
    if kids:
        await conn.execute(
            "UPDATE loom.audit_keys SET sealed_private = '' WHERE kid = ANY($1::text[])",
            list(kids),
        )


# -- the copy at the upgrade's boot (`audit_keys.copy_step`) -------------------------------


async def copy_rows(conn: Any, page: Sequence[dict[str, Any]]) -> int:
    """Insert a page of ClickHouse's rows; a kid Postgres holds already was written by the
    new build, so it is newer. A row holding text Postgres cannot store is left out and
    logged. The rows inserted."""
    kept = []
    for r in page:
        if pg.unstorable([r["kid"], r["algorithm"], r["sealed_private"], r["public_key"]]):
            log.warning("audit key %r holds text Postgres cannot store; not copied", r["kid"])
            continue
        kept.append(r)
    if not kept:
        return 0
    status = await conn.execute(
        f"INSERT INTO loom.audit_keys ({_COLUMNS}) "
        "SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], "
        "$5::timestamptz[], $6::timestamptz[], $7::timestamptz[]) ON CONFLICT (kid) DO NOTHING",
        [r["kid"] for r in kept],
        [r["algorithm"] for r in kept],
        [r["sealed_private"] for r in kept],
        [r["public_key"] for r in kept],
        [as_aware_utc(r["created_at"]) for r in kept],
        [as_aware_utc(r["activate_at"]) for r in kept],
        [as_aware_utc(r["retired_at"]) for r in kept],
    )
    return int(status.split()[-1])


async def kids() -> list[str]:
    """Every kid Postgres holds."""
    return [str(r["kid"]) for r in await pg.fetch("SELECT kid FROM loom.audit_keys")]

"""The memory journal's hourly partitions (`loom.memory_journal`; storage-authority.md,
"The journal and the vector stage"): which exist, and the DDL that adds one.

A partition is created as a table of its own and attached in the same transaction:
`ATTACH PARTITION` takes a lock on the journal that no read or write waits on, where
`CREATE TABLE ... PARTITION OF` would take one that every statement on the journal queues
behind while it waits. The journal's indexes and a cell's org triggers reach the new
partition with the attach."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from server.core import pg

# How far ahead of the current hour the partitions exist, so a refused DDL has two days of
# retries before a commit finds no partition for its hour.
AHEAD = timedelta(hours=48)
# How long a partition's DDL waits for a lock before it is refused and left to the next
# pass: what a commit queued behind it could wait at most.
LOCK_TIMEOUT = "100ms"

_EXISTING = (
    "SELECT now() AS now, ARRAY(SELECT c.relname::text FROM pg_inherits i "
    "JOIN pg_class c ON c.oid = i.inhrelid "
    "WHERE i.inhparent = 'loom.memory_journal'::regclass) AS names"
)
# Serializes two passes that overlap (a lease handover): the second finds the partition.
_PARTITION_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('loom.memory_journal', 0))"


def partition_name(hour: datetime) -> str:
    """The partition holding the commits of `hour` (UTC): memory_journal_YYYYMMDDHH."""
    return f"memory_journal_{hour.astimezone(UTC):%Y%m%d%H}"


def hours_ahead(now: datetime) -> list[datetime]:
    """The hours whose partitions should exist at `now`: the current one through AHEAD."""
    first = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return [first + timedelta(hours=h) for h in range(int(AHEAD / timedelta(hours=1)) + 1)]


async def existing() -> tuple[datetime, set[str]]:
    """The Postgres clock, which stamps commits, and the names of the journal's partitions."""
    row = await pg.fetchrow(_EXISTING)
    return row["now"], set(row["names"])


async def add_partition(hour: datetime) -> bool:
    """Create and attach the partition of `hour` unless it exists; False when a lock it
    needs was not taken within LOCK_TIMEOUT."""
    import asyncpg

    name = partition_name(hour)
    start = hour.astimezone(UTC)
    try:
        async with pg.connection() as conn, conn.transaction():
            await conn.execute(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
            await conn.execute(_PARTITION_LOCK)
            if await conn.fetchval("SELECT to_regclass($1)", f"loom.{name}") is not None:
                return True
            # No insert-triggered vacuum: a partition is written once and dropped whole, so
            # it would only set a visibility map nothing reads.
            await conn.execute(
                f"CREATE TABLE loom.{name} (LIKE loom.memory_journal INCLUDING DEFAULTS) "
                "WITH (autovacuum_vacuum_insert_threshold = -1)"
            )
            await conn.execute(
                f"ALTER TABLE loom.memory_journal ATTACH PARTITION loom.{name} "
                f"FOR VALUES FROM ('{start.isoformat()}') "
                f"TO ('{(start + timedelta(hours=1)).isoformat()}')"
            )
    except asyncpg.exceptions.LockNotAvailableError:
        return False
    return True

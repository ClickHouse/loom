"""The memory journal's hourly partitions (`loom.memory_journal`; storage-authority.md,
"The journal and the vector stage"): the steps that drop one past the journal's horizon.
Which exist and the DDL that adds one are `server.core.hourly_partitions`'.

No foreign key points at the journal, so nothing in Postgres stops a drop while a delivery
still points into the partition. Every statement that writes a delivery points it at a
journal row written in its own transaction (a commit, the carry-forward here), and a
delivery's unconfirmed marker names the revision of the row its delivery points at, so once
a partition's hour is past the horizon nothing new points into it. The drop carries forward
what still does, a marker's revision included, then checks that nothing does before it
detaches. It also carries forward each row stamped delivered late within the horizon, which
a republication after a ClickHouse restore reads by its stamp (`restore_backlog`). A
redaction and an erasure lock the deliveries, then the markers, then the late-stamped
journal rows of the revisions they scrub before they scrub the journal, and the drop locks
those it copies in the same order, so a copy commits before a scrub reads the journal, which
then finds it, or is read after the scrub commits."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from server.core import election_fence, hourly_partitions, org_registry, pg, unconfirmed
from server.core.hourly_partitions import LOCK_TIMEOUT, hour_of
from server.memory.store import pg_memory

log = logging.getLogger(__name__)

# The journal's table, whose hourly partitions `server.core.hourly_partitions` keeps.
TABLE = "memory_journal"
_STATE = hourly_partitions.state_sql(TABLE)
_PENDING = hourly_partitions.pending_sql(TABLE)
_DROP_LOCK = hourly_partitions.drop_lock_sql(TABLE)


def _attach(name: str) -> str:
    return hourly_partitions.attach_sql(TABLE, name)


def _detach(name: str, how: str) -> str:
    return hourly_partitions.detach_sql(TABLE, name, how)


async def start(*, migrating: bool) -> None:
    """Ready the journal for this process's commits and claims: the partitions ahead
    (`prepare`) and, in a process that migrates, a delivery's `committed_at` made NOT NULL
    (`require_commit_times`). A server's boot, and `loom migrate`, after which a server may
    boot without migrating."""
    await hourly_partitions.prepare(TABLE)
    if migrating:
        await require_commit_times()


# The deliveries pointing into the hour $1 to $2: those a drop carries forward, and must
# find none of once it has.
_POINTING = "loom.memory_deliveries d WHERE d.committed_at >= $1 AND d.committed_at < $2"
# The carry-forward's first statement: those deliveries locked in a commit's order (by seq).
# A redaction holding one is waited out here, so the copy, read by a later statement on a
# snapshot taken after that wait, holds the scrubbed text.
_LOCK_POINTING = f"SELECT 1 FROM {_POINTING} ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d"


def _lock_marked(name: str) -> str:
    """The carry-forward's second statement: the unconfirmed markers naming a revision in
    partition `name`, shared. A marked revision may have no delivery left to lock, so a
    redaction or an erasure locks these markers before it scrubs the journal
    (`pg_followers.lock_markers_sql`): the copy waits for one under way, and one that
    starts later waits for the copy and scrubs it too."""
    return (
        f"SELECT 1 FROM {unconfirmed.TABLE} u WHERE EXISTS (SELECT 1 FROM loom.{name} j "
        "WHERE (j.org, j.namespace, j.seq) = (u.org, u.namespace, u.seq)) "
        "ORDER BY u.org, u.namespace, u.id FOR SHARE OF u"
    )


# A copy's columns: a journal row's, its late stamp kept, committed at this statement's
# time.
_COPIED_COLUMNS = f"{pg_memory.JOURNAL_COLUMNS}, delivered_at"
_COPIED = ", ".join(
    "now()" if col == "committed_at" else f"j.{col}" for col in _COPIED_COLUMNS.split(", ")
)


def _marked(name: str) -> str:
    """The newest row in partition `name` of each seq an unconfirmed marker names, when no
    hour from the partition's end ($2) on holds a copy of it: the journal keeps a marker's
    revision while the marker lasts, so a drop carries the row forward and keeps a
    partition that still holds the only one."""
    return (
        f"SELECT DISTINCT ON (j.org, j.namespace, j.seq) j.* FROM loom.{name} j "
        f"WHERE EXISTS (SELECT 1 FROM {unconfirmed.TABLE} u "
        "WHERE (u.org, u.namespace, u.seq) = (j.org, j.namespace, j.seq)) "
        "AND NOT EXISTS (SELECT 1 FROM loom.memory_journal x "
        "WHERE (x.org, x.namespace, x.seq) = (j.org, j.namespace, j.seq) "
        "AND x.committed_at >= $2) ORDER BY j.org, j.namespace, j.seq, j.committed_at DESC"
    )


def _carry_forward(name: str) -> str:
    """Copy the rows of partition `name` that a delivery points at into the current hour
    and point the deliveries at the copies, which `_LOCK_POINTING` locked; and copy there
    the marked revisions the partition alone holds (`_marked`), whose markers
    `_lock_marked` locked. The rows are read from the partition's own table, each copy with
    its late stamp."""
    return (
        f"WITH owed AS (SELECT d.org, d.namespace, d.seq, d.committed_at FROM {_POINTING}), "
        f"copied AS (INSERT INTO loom.memory_journal ({_COPIED_COLUMNS}) SELECT {_COPIED} "
        f"FROM loom.{name} j JOIN owed o ON (j.org, j.namespace, j.seq, j.committed_at) "
        f"= (o.org, o.namespace, o.seq, o.committed_at) UNION ALL SELECT {_COPIED} "
        f"FROM ({_marked(name)}) j ON CONFLICT DO NOTHING) "
        "UPDATE loom.memory_deliveries d SET committed_at = now() FROM owed o "
        "WHERE (d.org, d.namespace, d.seq) = (o.org, o.namespace, o.seq)"
    )


def _late(name: str) -> str:
    """The rows of partition `name` stamped delivered late within the horizon ($1) that no
    later hour (from $2, the partition's end) holds a copy of, so a pass that keeps the
    partition attached copies none twice, nor one the carry-forward copied."""
    return (
        f"FROM loom.{name} j WHERE j.delivered_at >= now() - $1::interval "
        "AND NOT EXISTS (SELECT 1 FROM loom.memory_journal c WHERE c.org = j.org "
        "AND c.namespace = j.namespace AND c.seq = j.seq AND c.committed_at >= $2)"
    )


def _lock_late(name: str) -> str:
    """The late carry's lock: its rows (`_late`), shared, in key order. A late row may have
    no delivery or marker left to lock, so a session that scrubs or deletes stamped rows
    locks them first, in the same order, as `pg_followers.lock_late_sql` and an org
    deletion's journal batch (`org_scope.delete_pg_batch`) do: the copy waits for one under
    way, and one that starts later waits for the copy and reaches it too."""
    return (
        f"SELECT 1 {_late(name)} ORDER BY j.org, j.namespace, j.seq, j.committed_at FOR SHARE OF j"
    )


def _carry_late(name: str) -> str:
    """Copy the late rows of partition `name` (`_late`) into the current hour, each with its
    stamp: a republication after a restore to a point the stamp follows finds the row by it
    (`restore_backlog`)."""
    return (
        f"INSERT INTO loom.memory_journal ({_COPIED_COLUMNS}) SELECT {_COPIED} "
        f"{_late(name)} ON CONFLICT DO NOTHING"
    )


def _raise_floor(name: str) -> str:
    """Raise each namespace's floor (`loom.memory_journal_floor`) to the highest seq and the
    newest commit time of partition `name`, and its latest time the journal may lack a
    commit or a late delivery of to the later of the hour's end ($1) and the horizon's
    start ($2 ago), where the late carry stopped: run before the rows leave, so a reader
    that no longer sees them sees the floor that says the journal may lack them
    (`pg_memory._GAP`, `lacks_through`), and `loom reconcile` the newest write it may lack
    (`steps_pg.pg_written_after`)."""
    return (
        "INSERT INTO loom.memory_journal_floor AS f "
        "(org, namespace, through_seq, through_at, through_committed_at) "
        "SELECT org, namespace, max(seq), GREATEST($1, now() - $2::interval), max(committed_at) "
        f"FROM loom.{name} GROUP BY org, namespace "
        "ON CONFLICT (org, namespace) DO UPDATE "
        "SET through_seq = GREATEST(f.through_seq, EXCLUDED.through_seq), "
        "through_at = GREATEST(f.through_at, EXCLUDED.through_at), "
        "through_committed_at = GREATEST(f.through_committed_at, EXCLUDED.through_committed_at)"
    )


async def lacks_through() -> datetime | None:
    """The latest time the journal may lack a commit or a late delivery of, over every
    namespace's floor (`memory_journal_floor.through_at`), or None when it lacks none."""
    value = await pg.fetchval("SELECT max(through_at) FROM loom.memory_journal_floor")
    return value if isinstance(value, datetime) else None


async def drop_past(names: Sequence[str], keep: timedelta) -> tuple[int, str]:
    """Drop, in order, each table of `names` (partitions past `keep`, the horizon),
    starting with the partition a detach left pending: how many it dropped, and the one
    whose lock was not taken within LOCK_TIMEOUT ("" for none), which ends the step. A
    partition a delivery still points at once its rows were carried forward, or that alone
    holds a marked revision, is kept, attached if it was not. Nothing is done while another
    session holds the drops."""
    import asyncpg

    dropped = 0
    async with pg.dedicated() as conn:
        # Each statement waits LOCK_TIMEOUT at most, the detach outside a transaction
        # included; the session closes with the step.
        await conn.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        if not await conn.fetchval(_DROP_LOCK):
            return 0, ""
        # Postgres refuses a new detach while one is pending, so finish that one first. It
        # is behind even if `names` (read on an earlier clock) leaves it out: only this step
        # detaches, and only partitions behind.
        pending = await conn.fetchval(_PENDING)
        if pending:
            names = [pending, *(name for name in names if name != pending)]
        for name in names:
            try:
                dropped += await _drop(conn, name, keep)
            except asyncpg.exceptions.LockNotAvailableError:
                return dropped, name
    return dropped, ""


async def _drop(conn: Any, name: str, keep: timedelta) -> bool:
    state = await conn.fetchval(_STATE, f"loom.{name}")
    if state is None:
        return False
    start = hour_of(name)
    hour = (start, start + timedelta(hours=1))
    # A delivery pointing into it, or a marker naming a revision it alone holds.
    pointed = f"SELECT EXISTS (SELECT 1 FROM {_POINTING}) OR EXISTS ({_marked(name)})"
    if state == "attached":
        async with conn.transaction():
            await conn.execute(_LOCK_POINTING, *hour)
            await conn.execute(_lock_marked(name))
            await conn.execute(_carry_forward(name), *hour)
            await conn.execute(_lock_late(name), keep, hour[1])
            await conn.execute(_carry_late(name), keep, hour[1])
        if await conn.fetchval(pointed, *hour):
            log.warning("journal partition %s: a delivery or a marker still needs it; kept", name)
            return False
        await conn.execute(_raise_floor(name), hour[1], keep)
        # Waits for every transaction that could still see the partition; a timeout in
        # that wait leaves it pending, finished below by the next pass.
        await conn.execute(_detach(name, "CONCURRENTLY"))
    async with conn.transaction():
        if state == "pending":
            await conn.execute(_detach(name, "FINALIZE"))
        if await conn.fetchval(pointed, *hour):
            # Pointed at before the detach finished: back in the journal.
            await conn.execute(_attach(name))
            return False
        await conn.execute(_raise_floor(name), hour[1], keep)
        await conn.execute(f"DROP TABLE loom.{name}")
    return True


# `memory_deliveries.committed_at`'s CHECK while it becomes NOT NULL, and what is done:
# whether the column is NOT NULL and whether the CHECK is there.
_COMMIT_TIME_CHECK = "memory_deliveries_committed_at_set"
_COMMIT_TIME_STATE = (
    "SELECT a.attnotnull AS required, EXISTS (SELECT 1 FROM pg_constraint c "
    "WHERE c.conrelid = a.attrelid AND c.conname = $1) AS checked FROM pg_attribute a "
    "WHERE a.attrelid = 'loom.memory_deliveries'::regclass AND a.attname = 'committed_at'"
)


def commit_time_steps(required: bool, checked: bool) -> list[str]:
    """What is left of making `memory_deliveries.committed_at` NOT NULL: a CHECK added NOT
    VALID, validated (which blocks no write), then SET NOT NULL, which the validated CHECK
    spares its scan, then the CHECK dropped."""
    steps = []
    if not required:
        if not checked:
            steps.append(
                f"ADD CONSTRAINT {_COMMIT_TIME_CHECK} CHECK (committed_at IS NOT NULL) NOT VALID"
            )
        steps += [
            f"VALIDATE CONSTRAINT {_COMMIT_TIME_CHECK}",
            "ALTER COLUMN committed_at SET NOT NULL",
        ]
    if steps or checked:
        steps.append(f"DROP CONSTRAINT {_COMMIT_TIME_CHECK}")
    return [f"ALTER TABLE loom.memory_deliveries {step}" for step in steps]


async def require_commit_times() -> bool:
    """Make `memory_deliveries.committed_at` NOT NULL (`commit_time_steps`) once every
    delivery an older build wrote points at the journal (migration 137): a process that
    migrates (`start`), under the Postgres migrations' lock, so one does it and the others
    find it done. Each step waits LOCK_TIMEOUT at most for its lock, so a commit queued
    behind it waits no longer, and is tried five times; one still refused is left to the
    next process that migrates, since every writer sets the column. Whether the column is
    NOT NULL."""
    import asyncpg

    from server.core.schema import pg_migrate

    async with pg.migration_session() as conn:
        await pg_migrate.lock(conn, pg_migrate.LOCK_KEY)
        try:
            await conn.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
            state = await conn.fetchrow(_COMMIT_TIME_STATE, _COMMIT_TIME_CHECK)
            for step in commit_time_steps(state["required"], state["checked"]):
                await pg.retry_lock_waits(
                    "memory_deliveries.committed_at", partial(conn.execute, step)
                )
        except asyncpg.exceptions.LockNotAvailableError:
            log.warning(
                "memory_deliveries.committed_at: a lock was not taken; the next process "
                "that migrates tries again"
            )
            return False
        finally:
            await pg_migrate.unlock(conn, pg_migrate.LOCK_KEY)
    return True


async def trim_redactions(keep: timedelta) -> int:
    """Delete the redaction rows older than `keep`, the journal's horizon: ClickHouse's
    history holds those redactions by then. How many it deleted. Leader-only: fenced by the
    workers election's term."""
    done = await pg.execute(
        "DELETE FROM loom.memory_redactions WHERE redacted_at < now() - $1::interval "
        f"AND {org_registry.pg_unfenced_sql('memory_redactions.org')} "
        f"AND {election_fence.fence(2, 3)}",
        keep,
        *election_fence.fence_args(),
    )
    return int(done.split()[-1])

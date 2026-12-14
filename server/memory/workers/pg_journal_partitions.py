"""pg_journal_partitions — keeps the memory journal's hourly partitions (`loom.memory_journal`)
48 hours ahead of the Postgres clock and drops the past ones that hold no row
(storage-authority.md, "The journal and the vector stage"). Runs only under the Postgres
authority, every 10 seconds.

A pass reads the journal's tables, adds the missing hours in order, each in its own
transaction, then detaches and drops each partition whose hour ended an hour or more ago
and that holds no row (`pg_journal.drop_empty`). Every DDL waits at most 100 ms for a
lock; a refused one ends its step, and the next pass, 10 seconds later, tries it again.
Two passes at once are harmless: the second finds each partition the first made, and
skips the drops while the first holds them.

Each pass that reads the tables reports, for the gauges, how far ahead the partitions
run, how long past the horizon the oldest one's hour ended, and how long the DDL has been
refused with no pass going through.
"""

from __future__ import annotations

import logging
import time

from server.memory.store import pg_journal
from server.memory.workers.pg_payload_clear import effective_horizon_minutes
from server.observability import pg_pipeline
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "pg_journal_partitions"

# When a pass was first refused, since the last pass that went through (monotonic).
_refused_since: float | None = None


async def run_pass() -> dict[str, int]:
    """The partitions this pass added and dropped, and 1 in `refused` when a lock refused
    one."""
    found = await pg_journal.existing()
    due = [
        h
        for h in pg_journal.hours_ahead(found.now)
        if pg_journal.partition_name(h) not in found.attached
    ]
    past = pg_journal.behind(found.now, found.tables)
    outcome = {"added": 0, "dropped": 0, "refused": 0}
    if not due and not past:
        _report(found, refused=False)
        pass_context.mark_idle()
        return outcome
    with record_pass(WORKER) as rec:
        refused = ""
        for hour in due:
            if not await pg_journal.add_partition(hour):
                refused = pg_journal.partition_name(hour)
                break
            outcome["added"] += 1
        if past and not refused:
            outcome["dropped"], refused = await pg_journal.drop_empty(past)
        if refused:
            log.warning(
                "journal partition %s: a lock was not taken within %s; retried next pass",
                refused,
                pg_journal.LOCK_TIMEOUT,
            )
            outcome["refused"] = 1
        rec.outcome = outcome
    _report(found, refused=bool(refused))
    return outcome


def _report(found: pg_journal.Partitions, *, refused: bool) -> None:
    """The gauges' reading of the tables the pass found, and how long the DDL has been
    refused."""
    global _refused_since
    now = time.monotonic()
    if not refused:
        _refused_since = None
    elif _refused_since is None:
        _refused_since = now
    end = pg_journal.oldest_end(found.tables)
    horizon_s = effective_horizon_minutes() * 60.0
    pg_pipeline.set_journal(
        pg_pipeline.Journal(
            ahead_s=pg_journal.ahead(found.now, found.attached).total_seconds(),
            past_horizon_s=None if end is None else (found.now - end).total_seconds() - horizon_s,
            refused_s=0.0 if _refused_since is None else now - _refused_since,
        )
    )

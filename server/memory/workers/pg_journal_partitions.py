"""pg_journal_partitions — keeps the memory journal's hourly partitions (`loom.memory_journal`)
48 hours ahead of the Postgres clock (storage-authority.md, "The journal and the vector
stage"). Runs only under the Postgres authority, every 10 seconds.

A pass reads the partitions that exist and adds the missing hours in order, each in its own
transaction, whose DDL waits at most 100 ms for a lock (`pg_journal.add_partition`). A
refused one ends the pass: the next pass, 10 seconds later, tries it again. A pass drops
nothing. Two passes at once are harmless: the second finds each partition the first made.
"""

from __future__ import annotations

import logging

from server.memory.store import pg_journal
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "pg_journal_partitions"


async def run_pass() -> dict[str, int]:
    """The partitions this pass added, and 1 in `refused` when a lock refused one."""
    now, names = await pg_journal.existing()
    due = [h for h in pg_journal.hours_ahead(now) if pg_journal.partition_name(h) not in names]
    if not due:
        pass_context.mark_idle()
        return {"added": 0, "refused": 0}
    with record_pass(WORKER) as rec:
        outcome = {"added": 0, "refused": 0}
        for hour in due:
            if not await pg_journal.add_partition(hour):
                log.warning(
                    "journal partition %s: a lock was not taken within %s; retried next pass",
                    pg_journal.partition_name(hour),
                    pg_journal.LOCK_TIMEOUT,
                )
                outcome["refused"] = 1
                break
            outcome["added"] += 1
        rec.outcome = outcome
    return outcome

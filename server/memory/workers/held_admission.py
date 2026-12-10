"""Held write admission: commits the writes the Postgres authority held, or records why
not (`server.memory.app.held_admission`).

Each pass leases up to LOOM_PG_HELD_ADMISSION_BATCH_ROWS of the held writes of the namespace
whose writes wait longest, for LOOM_PG_HELD_ADMISSION_LEASE_SECONDS, and admits them in that
order, giving each and the batch's starts a third of the lease or of the pass deadline's
floor, whichever is shorter, so a pass ends within its deadline and its lease; a write it
leaves held (its embedder still down, a check it cannot read, its time run out) is taken
again once that lease ends, one behind an older write of its key or not started once no
other write of its namespace is leased. Its outcome counts the verdicts, the undecided
writes a pass may take (`held`), how long the oldest of them has waited (`oldest_held_s`)
and those of the orgs that are not active (`held_inactive_orgs`), which a rollback's drain
watches (rolling-upgrades rule 187). Idle while nothing is held; it runs only under the
Postgres authority.
"""

from __future__ import annotations

from server.core import org_registry
from server.memory.store import pg_held_admission
from server.settings import settings
from server.workers import pass_context
from server.workers.registry import DEADLINE_FLOOR_SECONDS
from server.workers.status import record_pass


async def run_pass() -> dict[str, int]:
    from server.memory.app.held_admission import admit_batch

    with record_pass("held_admission") as rec:
        lease_s = settings.pg_held_admission_lease_seconds
        budget_s = min(lease_s, DEADLINE_FLOOR_SECONDS) / 3
        counts = dict(await admit_batch(settings.pg_held_admission_batch_rows, lease_s, budget_s))
        held, oldest, inactive = await pg_held_admission.backlog(
            await org_registry.work_refused() or []
        )
        if not counts:
            pass_context.mark_idle()
        counts.update(held=held, oldest_held_s=oldest, held_inactive_orgs=inactive)
        rec.outcome = counts
    return counts

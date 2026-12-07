"""Relink worker: row links for the facts rows hold by their key's link alone.

One pass continues the sweep its cursor names (`memory.app.graph_relink`) for a share of
its deadline and leaves the cursor on its `loom.worker_status` row, so another process
resumes it. The pass repeats at `graph_relink_interval_s`: a write served by a build
that links no row at a value's current hash is linked by the next sweep. Idempotent: a
linked fact is no longer found, and a link written twice is one row.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core.repo_base import _CHClient
from server.memory.domain.graph_relink import WORKER, Cursor
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# The share of the pass deadline spent reading pages: the rest is for the page in hand.
_BUDGET_SHARE = 0.8  # not a setting: derived from the pass deadline


async def run_pass(ch: _CHClient | None = None) -> dict[str, Any]:
    from server.core.repo_base import _default_client
    from server.memory.app.graph_relink import relink
    from server.workers.registry import pass_deadline_seconds

    ch = ch or _default_client()
    cursor = Cursor.parse(pass_context.resume_cursor())
    with record_pass(WORKER) as rec:
        progress = await relink(ch, cursor, seconds=pass_deadline_seconds(WORKER) * _BUDGET_SHARE)
        # The facts found with no link at their row's current value are the gauge
        # `loom.integrity.graph_facts_unlinked`; the links written are the rows.
        outcome = {
            "items_planned": progress.found,
            "items_done": progress.written,
            "rows_written": progress.written,
            "sweeps": progress.cursor.sweeps,
            "swept": progress.swept,
        }
        rec.outcome = outcome
    if not progress.found:
        pass_context.mark_idle()
    else:
        log.info(
            "graph_relink: %d facts found without a link, %d links written",
            progress.found,
            progress.written,
        )
    return outcome


async def first_pass_due() -> bool:
    """The first pass runs at start until a first sweep has finished: the read rule of
    a namespace waits for it."""
    from server.workers import status_store

    return Cursor.parse(await status_store.resume_cursor(WORKER)).sweeps == 0

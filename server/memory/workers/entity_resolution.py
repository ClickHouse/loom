"""The entity suggestion pass: pairs name-only mentions and records that share a name or a
reused key with candidate records, as suggestions for a namespace admin.

The pass is `server.memory.app.entity_suggest_pass`
(docs/architecture/entity-identity.md#the-suggestion-pass). One pass walks the namespaces
that hold an entity kind from where the last stopped (its cursor on `loom.worker_status`)
until the last one or its paging time is over. It writes nothing until every live replica
runs the build that holds the suggestion table."""

from __future__ import annotations

import logging
import time
from typing import Any, Final

from server.core.repo_base import _CHClient
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "entity_resolution"
# not a setting: one pass's paging time, under the default deadline
MAX_PASS_SECONDS: Final = 240.0


async def run_pass(ch: _CHClient | None = None) -> dict[str, Any]:
    from server.auth.machines import fleet_at
    from server.core.repo_base import _default_client
    from server.memory.app.entity_suggest_pass import run
    from server.memory.domain.entity_kinds import ENTITY_PAIRS_MIGRATION
    from server.memory.domain.entity_suggest import Cursor

    ch = ch or _default_client()
    with record_pass(WORKER) as rec:
        if not await fleet_at(ch, ENTITY_PAIRS_MIGRATION):
            rec.outcome = {"waiting": "fleet"}
            pass_context.mark_idle()
            return rec.outcome
        # The walk wraps around, so the newest cursor is where it stands; a namespace a
        # stale one passes over keeps its watermark and is read on the next lap.
        cursor = Cursor.parse(pass_context.resume_cursor())
        progress = await run(ch, cursor, deadline=time.monotonic() + MAX_PASS_SECONDS)
        outcome = {
            "waiting": progress.waiting,
            "namespaces": progress.namespaces,
            "mentions": progress.mentions,
            "records": progress.records,
            "opened": progress.opened,
            "refreshed": progress.refreshed,
            "outranked": progress.outranked,
            "dropped_over_cap": progress.dropped_over_cap,
            "aged_out": progress.aged_out,
            "behind": progress.behind,
        }
        rec.outcome = outcome
    if progress.waiting:
        log.info("entity_resolution: waiting for %s", progress.waiting)
    return outcome

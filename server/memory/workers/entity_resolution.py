"""The entity suggestion pass: pairs name-only mentions and records that share a name or a
reused key with candidate records, as suggestions for a namespace admin.

The pass is `server.memory.app.entity_suggest_pass`
(docs/architecture/entity-identity.md#the-suggestion-pass). One pass walks the namespaces
that hold an entity kind from where the last stopped (its cursor on `loom.worker_status`)
until the last one, or until less than NAMESPACE_BUDGET_SECONDS is left of the pass
deadline: a long walk ends behind with its outcome recorded, before the supervisor would
cut it. A namespace left a full window is passed again while the pass has time. A walk
that ends behind, or still leaves a namespace a full window, is followed by the next after
`knowledge_entity_resolution_behind_interval_seconds`. It writes nothing until every live
replica runs the build that holds the suggestion table."""

from __future__ import annotations

import logging
import time
from typing import Any, Final

from server.core.repo_base import _CHClient
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "entity_resolution"
# not a setting: the deadline of one pass
MAX_PASS_SECONDS: Final = 240.0
# not a setting: what a walk keeps of the pass deadline to finish the namespace in hand; it
# starts no namespace with less left
NAMESPACE_BUDGET_SECONDS: Final = 60.0


async def run_pass(ch: _CHClient | None = None) -> dict[str, Any]:
    from server.auth.machines import fleet_at
    from server.core.repo_base import _default_client
    from server.memory.app.entity_suggest_pass import run
    from server.memory.domain.entity_kinds import ENTITY_PAIRS_MIGRATION

    ch = ch or _default_client()
    with record_pass(WORKER) as rec:
        if not await fleet_at(ch, ENTITY_PAIRS_MIGRATION):
            rec.outcome = {"waiting": "fleet"}
            pass_context.mark_idle()
            return rec.outcome
        # The supervisor's deadline clock started before this pass; outside it, the pass
        # takes its own.
        left = min(pass_context.time_left(), MAX_PASS_SECONDS)
        progress = await run(ch, deadline=time.monotonic() + left - NAMESPACE_BUDGET_SECONDS)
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
            "recounted": progress.recounted,
            "unmentioned": progress.unmentioned,
            "behind": progress.behind,
        }
        rec.outcome = outcome
    if progress.waiting:
        log.info("entity_resolution: waiting for %s", progress.waiting)
    return outcome

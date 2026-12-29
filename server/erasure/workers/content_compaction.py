"""The compaction pass on content shards (`server.erasure.app.content_compaction`). Postgres
authority only: only content shards hold its rows. It holds no lease of its own.

The worker looks every 10 minutes, and a pass starts once
`erasure_compaction_interval_hours` after the start of the last one that went through every
shard: the cursor on its status row holds that start, so the next lease holder keeps the
interval. A pass cut short leaves the cursor as it was, and the next look starts again.
"""

from __future__ import annotations

import time
from typing import Any

from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

WORKER = "content_compaction"


async def run_pass() -> dict[str, Any]:
    from server.erasure.app import content_compaction

    with record_pass(WORKER) as rec:
        now = int(time.time())
        last = _last_start()
        if now - last < settings.erasure_compaction_interval_hours * 3600:
            pass_context.mark_idle()
            rec.outcome = {"last_pass_started": last}
            return rec.outcome
        result = await content_compaction.run()
        pass_context.set_cursor(str(now))
        rec.outcome = result.as_dict()
    return rec.outcome


def _last_start() -> int:
    """When the last pass started, Unix seconds; 0 before the first."""
    try:
        return int(pass_context.resume_cursor() or 0)
    except ValueError:
        return 0

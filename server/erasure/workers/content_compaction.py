"""The compaction pass on content shards (`server.erasure.app.content_compaction`). Postgres
authority only: only content shards hold its rows. It holds no lease of its own.

The worker looks every 10 minutes, and a pass over every shard starts once
`content_compaction_interval_hours` after the last one started; each shard rewrites its
masked parts once its own compaction bound is due (`server.erasure.domain.compaction_bound`).
The cursor on its status row holds that start and the shards whose run failed, so the next
lease holder keeps both: each look runs the failed shards again until their run goes
through. A pass cut short leaves the cursor as it was, and the next look starts again.
"""

from __future__ import annotations

import json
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
        started, failed = _cursor()
        due = now - started >= settings.content_compaction_interval_hours * 3600
        if not due and not failed:
            pass_context.mark_idle()
            rec.outcome = {"last_pass_started": started}
            return rec.outcome
        result = await content_compaction.run(None if due else failed)
        if due:
            started = now
        pass_context.set_cursor(json.dumps({"started": started, "failed": result.failed}))
        rec.outcome = result.as_dict()
    return rec.outcome


def _cursor() -> tuple[int, list[int]]:
    """When the last pass over every shard started, Unix seconds (0 before the first), and
    the shards whose run failed since."""
    try:
        started = int(pass_context.resume_key("started") or 0)
        failed = [int(s) for s in pass_context.resume_key("failed") or ()]
    except (TypeError, ValueError):
        return 0, []
    return started, failed

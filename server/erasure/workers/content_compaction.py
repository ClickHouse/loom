"""The compaction pass on content shards (`server.erasure.app.content_compaction`). Postgres
authority only: only content shards hold its rows. It holds no lease of its own.

The worker looks every 10 minutes, and a pass over every shard starts once
`content_compaction_interval_hours` after the last one started; each shard rewrites its
masked parts once its own compaction bound is due (`server.erasure.domain.compaction_bound`).
The cursor on its status row holds that start, the shards whose run failed and the shards
whose rewrite waits for a writer replica, each with when its bound ends, so the next lease
holder keeps them: each look runs the failed and the waiting shards again until their run
goes through. A pass cut short leaves the cursor as it was, and the next look starts again.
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
        started, failed, deferred = _cursor()
        due = now - started >= settings.content_compaction_interval_hours * 3600
        if not due and not failed and not deferred:
            pass_context.mark_idle()
            rec.outcome = {"last_pass_started": started}
            return rec.outcome
        result = await content_compaction.run(None if due else sorted({*failed, *deferred}))
        if due:
            started = now
        cursor = {"started": started, "failed": result.failed, "deferred": result.deferred}
        pass_context.set_cursor(json.dumps(cursor))
        rec.outcome = result.as_dict()
    return rec.outcome


def _cursor() -> tuple[int, list[int], dict[int, int]]:
    """When the last pass over every shard started, Unix seconds (0 before the first), the
    shards whose run failed since, and those whose rewrite waits for a writer replica, each
    with when its bound ends."""
    try:
        started = int(pass_context.resume_key("started") or 0)
        failed = [int(s) for s in pass_context.resume_key("failed") or ()]
        deferred = _deferred(pass_context.resume_key("deferred"))
    except (TypeError, ValueError, AttributeError):
        return 0, [], {}
    return started, failed, deferred


def _deferred(value: Any) -> dict[int, int]:
    """The cursor's waiting shards, each with when its bound ends (JSON keys are strings)."""
    return {int(s): int(ends) for s, ends in (value or {}).items()}


async def deferred_past_bound(ch: Any) -> dict[int, float]:
    """The shards whose rewrite waits for a writer replica past their compaction bound, each
    with the hours past it now, from the cursor the worker's last pass left on `ch`. Raises
    what the read raises, and on a cursor it cannot read."""
    from server.workers import status_store

    text = await status_store.read_resume_cursor(WORKER, ch=ch)
    cursor = json.loads(text) if text else {}
    now = time.time()
    return {
        shard: (now - ends) / 3600
        for shard, ends in _deferred(cursor.get("deferred")).items()
        if ends < now
    }

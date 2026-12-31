"""The hourly refresh of the cell's term statistics from the term counts content shards
changed (`server.knowledge.app.content_term_stats`). Postgres authority only: only content
shards hold term counts. It holds no lease of its own."""

from __future__ import annotations

from typing import Any

from server.core.ch import set_query_tag
from server.workers.status import record_pass

WORKER = "content_term_stats"


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import content_term_stats

    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        result = await content_term_stats.refresh()
        rec.outcome = result.as_dict()
    return result.as_dict()

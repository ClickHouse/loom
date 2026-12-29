"""The hourly look at the content shards Loom backs up
(`server.knowledge.app.content_backups`). Postgres authority only: only content shards are
backed up here. Each shard's look runs under the shard's own lease."""

from __future__ import annotations

from typing import Any

from server.workers.status import record_pass


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import content_backups

    with record_pass("content_backups") as rec:
        result = await content_backups.run()
        rec.outcome = result.as_dict()
    return result.as_dict()

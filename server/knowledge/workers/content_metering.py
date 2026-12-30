"""The hourly metering of content shards' stored bytes and search CPU
(`server.knowledge.app.content_metering`). Postgres authority only: only content shards
hold `metering` rows. It holds no lease of its own."""

from __future__ import annotations

from typing import Any

from server.workers.status import record_pass


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import content_metering

    with record_pass("content_metering") as rec:
        result = await content_metering.meter()
        rec.outcome = result.as_dict()
    return result.as_dict()

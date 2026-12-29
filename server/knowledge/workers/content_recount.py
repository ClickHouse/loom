"""The daily recount of the term counts, documents and chunks without a vector of content
namespaces marked after a retried or lost count write or an ended version
(`server.knowledge.app.content_recount`). Postgres authority only: only content shards hold
marks. It holds no lease of its own."""

from __future__ import annotations

from typing import Any

from server.workers.status import record_pass


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import content_recount

    with record_pass("content_recount") as rec:
        result = await content_recount.recount()
        rec.outcome = result.as_dict()
    return result.as_dict()


async def first_pass_due() -> bool:
    """Always: a namespace marked after a lost count write is recounted at boot, not up to
    a day later, and a pass with no mark reads only each shard's small `pass_marks`."""
    return True

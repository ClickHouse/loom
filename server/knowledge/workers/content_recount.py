"""The daily recount of the term counts, documents and chunks without a vector of content
namespaces marked after a retried or lost count write or an ended version
(`server.knowledge.app.content_recount`). Postgres authority only: only content shards hold
marks. It holds no lease of its own."""

from __future__ import annotations

from typing import Any

from server.workers.registry import FIRST_PASS_DUE_TIMEOUT_SECONDS
from server.workers.status import record_pass


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import content_recount

    with record_pass("content_recount") as rec:
        result = await content_recount.recount()
        rec.outcome = result.as_dict()
    return result.as_dict()


async def first_pass_due() -> bool:
    """A namespace marked on any serving shard, as a writer that recovers from a crash marks
    it, is recounted at start, not up to a day later; with no mark the first pass keeps the
    due time the last one set."""
    from server.knowledge.app import content_recount

    # Half the supervisor's bound on the check: a shard cut at its own bound still leaves
    # the check time to answer.
    return await content_recount.marked_anywhere(FIRST_PASS_DUE_TIMEOUT_SECONDS / 2)

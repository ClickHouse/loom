"""The hourly masking pass on content shards (`server.erasure.app.content_masking`).
Postgres authority only: only content shards hold its rows. It holds no lease of its own."""

from __future__ import annotations

from typing import Any

from server.workers.status import record_pass


async def run_pass() -> dict[str, Any]:
    from server.erasure.app import content_masking

    with record_pass("content_masking") as rec:
        result = await content_masking.run()
        rec.outcome = result.as_dict()
    return result.as_dict()


async def first_pass_due() -> bool:
    """Always: an erasure's rows are masked from boot on, not after a boot wait, and a pass
    with nothing to mask reads only each shard's `placement` and `pass_marks`."""
    return True

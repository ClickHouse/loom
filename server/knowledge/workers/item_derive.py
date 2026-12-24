"""Derives a source's stored items again from their stored rows after a profile apply, a
build that applies a new rule class, or a derive a failed wave left pending, and gives
the items stored before the link writers ran their lookup alias
(`server.knowledge.app.item_derive`)."""

from __future__ import annotations

import dataclasses
import logging

from server.knowledge.app.item_derive import WORKER, DerivePassResult
from server.knowledge.app.item_derive import run_pass as run_derive
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.knowledge_item_derive")


async def run_pass() -> DerivePassResult:
    from server.workers.registry import pass_deadline_seconds

    # No root span: a span opened before a mirrored source's work cannot hide its length.
    with record_pass(WORKER, trace_pass=False) as rec:
        result = await run_derive(deadline_s=pass_deadline_seconds(WORKER))
        if result.private_work:
            if result.errors:
                logger.warning("%s: SYNC_FAILED", WORKER)
        else:
            log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    return result


def outcome(result: DerivePassResult) -> dict[str, int]:
    """The pass's counts as `loom.worker_status` reads them; a pass that reached a mirror
    keeps its code alone (`status._record_result`)."""
    return {**dataclasses.asdict(result.counted), "leased": result.leased, "failed": result.failed}

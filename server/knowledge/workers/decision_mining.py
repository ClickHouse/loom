"""Mines decisions from the documents of every source that mines, newest said first, a
thread once its quiet period passed (`server.knowledge.app.decision_mining`)."""

from __future__ import annotations

import logging

from server.knowledge.app.decision_mining import WORKER, MiningPassResult
from server.knowledge.app.decision_mining import run_pass as run_mining
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.decision_mining")


async def run_pass() -> MiningPassResult:
    from server.workers.registry import pass_deadline_seconds

    with record_pass(WORKER) as rec:
        result = await run_mining(deadline_s=pass_deadline_seconds(WORKER))
        log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    return result


def outcome(result: MiningPassResult) -> dict[str, int | str]:
    """The pass's counts as `loom.worker_status` reads them."""
    return {
        "items_planned": result.orgs,
        "items_done": result.mined,
        "rows_written": result.discovered,
        "forgotten": result.forgotten,
        "flagged_pinned": result.flagged,
        "unextracted": result.given_up,
        "failed": result.failed,
        "skipped": result.skipped,
        "waiting": result.waiting,
        "queued": result.queued,
        "left_out": result.left_out,
        "mining_held_notice": result.held_notice,
        "mining_held_no_entry": result.held_no_entry,
        "stored_apart": len(result.stored_apart),
        "stop": result.stop,
    }

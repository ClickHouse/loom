"""States again each decision version a privacy removal stripped while another source still
supports it, from its remaining sources' quotes, and purges each one not stated again by its
deadline, 24 hours after the removal (`server.memory.app.decision_rederive`;
docs/architecture/decision-lineage.md, "Re-derivation"). An erasure step: the mining switch
and budget are not read, the notice and the namespace's cost cap are."""

from __future__ import annotations

import logging
from typing import Final

from server.memory.app.decision_rederive import PassResult, call_seconds
from server.memory.app.decision_rederive import run_pass as run_rederive
from server.memory.domain.decision_rederive import WORKER
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.decision_rederive")

# not a setting: the span at the start of a pass in which a try may start, inside the
# 60 s interval
TRY_SECONDS: Final = 40.0
# not a setting: what a pass keeps of its deadline for the writes of the version in hand,
# so no model call starts that would leave them none
WRITE_SECONDS: Final = 10.0


def max_pass_seconds() -> float:
    """The pass deadline, read at each pass's admission: the span in which tries start,
    then the longest model call (`decision_rederive.call_seconds`, the deployment's call
    timeout) and its writes, so the supervisor never cuts a call the pass started."""
    return TRY_SECONDS + call_seconds() + WRITE_SECONDS


async def run_pass() -> PassResult:
    from server.workers.registry import pass_deadline_seconds

    with record_pass(WORKER) as rec:
        result = await run_rederive(deadline_s=pass_deadline_seconds(WORKER) - WRITE_SECONDS)
        log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = {
            "items_done": result.done,
            "purged": result.purged,
            "failed": result.failed,
            "waiting": result.waiting,
        }
    return result

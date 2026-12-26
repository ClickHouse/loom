"""Probe each document source whose last turn failed or whose upstream API is turned off,
on the one probe schedule (`server.knowledge.app.scheduled_probes`)."""

from __future__ import annotations

import logging
from typing import Final

from server.knowledge.app.scheduled_probes import PROBE_STARTS_S, WORKER, ProbePass, run_once
from server.settings.catalog import source_probe_timeout_cap_s
from server.workers import pass_context
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.knowledge_source_probes")

# not a setting: the reads before the probes and the writes after the last one
_AROUND_PROBES_S: Final = 60.0
# The pass deadline: no probe starts after `PROBE_STARTS_S`, and each ends within the probe
# timeout. That setting is live, so the deadline counts its ceiling, never the value a pass
# reads at its start, which a runtime update may raise before the pass reads it.
MAX_PASS_S: Final = PROBE_STARTS_S + source_probe_timeout_cap_s() + _AROUND_PROBES_S


async def run_pass() -> ProbePass:
    with record_pass(WORKER) as rec:
        result = await run_once()
        log_pass_errors(logger, WORKER, result.errors)
        counts = {
            "planned": result.planned,
            "probed": result.probed,
            "failed": result.failed,
            "skipped": result.skipped,
            "left": result.left,
        }
        pass_context.public_counts(**counts)
        rec.outcome = {"items_planned": result.planned, "items_done": result.probed, **counts}
    return result

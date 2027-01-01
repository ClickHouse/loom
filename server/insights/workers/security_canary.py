"""The security canary's worker: while LOOM_SECURITY_CANARY_ENABLED is on, a round of the
probes the deployment must refuse once per LOOM_SECURITY_CANARY_INTERVAL_S. Each pass
reads both, so a change applies without a restart. The pass starts the round in the
background and returns (`server.insights.app.security_canary`); the round's lease keeps
one running in the deployment.

Each pass reports the newest finished round, so the worker's row under Health > Workers
shows its last result whether or not the pass started one. An outcome holds strings and
lists alone: `/v1/health` and `ops.health` show a worker's row to callers who are not
platform admins with its numbers and flags kept (`shown_worker_row`), and how many checks
passed, or that a round started, tells them whether the canary runs.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from server.core.ch import own_write_reads
from server.core.datetimes import utc_now
from server.insights.app import security_canary as app
from server.settings import settings


def _report(found: app.Newest) -> dict[str, Any]:
    """What a pass reports of the newest finished round."""
    out = found.outcome()
    return {
        "last_round": found.round_id,
        "finished_at": found.ended_at.isoformat(),
        "passed": list(out.passed),
        "failed": list(out.failed),
        "not_run": [check for check, _ in out.not_run],
    }


async def run_pass() -> dict[str, Any]:
    if not settings.security_canary_enabled:
        return {"skipped": "disabled"}
    org = settings.security_canary_org
    if not org:
        return {"skipped": "org_unset"}  # Health warns security_canary_org_unset
    if not await app.takes_org(org):
        return {"skipped": "org_not_taken"}  # another cell's, or Health says why
    with own_write_reads():  # a round that just ended is not due again
        found = await app.newest(org)
    last = _report(found) if found is not None else {}
    interval = timedelta(seconds=settings.security_canary_interval_s)
    if found is not None and utc_now() - found.started_at < interval:
        return {"skipped": "not_due", **last}
    try:
        round_id, started = await app.start_or_attach(org)
    except app.OrgElsewhere:  # the org's state changed between the two reads
        return {"skipped": "org_not_taken", **last}
    except app.OrgAbsorbing:  # its passes would delete the round's rows
        return {"skipped": "absorb_unlanded", **last}
    return {"started" if started else "attached": round_id, **last}

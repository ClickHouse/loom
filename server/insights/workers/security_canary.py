"""The security canary's worker: while LOOM_SECURITY_CANARY_ENABLED is on, a round of the
probes the deployment must refuse once per LOOM_SECURITY_CANARY_INTERVAL_S. Each pass
reads both, so a change applies without a restart. The pass starts the round in the
background and returns (`server.insights.app.security_canary`); the round's lease keeps
one running in the deployment.

Each pass reports the newest finished round, so the worker's row under Health > Workers
shows its last result whether or not the pass started one.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from server.core import org_registry
from server.core.datetimes import as_aware_utc, utc_now
from server.insights.app import security_canary as app
from server.insights.domain import security_canary as canary
from server.insights.store import security_canary as store
from server.settings import settings


async def _last(org: str) -> tuple[dict[str, Any], Any]:
    """(what the pass reports of the newest finished round, when it started)."""
    latest = await store.latest_round(org, window_s=app.window_s())
    if latest is None:
        return {}, None
    rows = await store.round_checks(org, str(latest["round_id"]), window_s=app.window_s())
    out = canary.outcome(rows)
    report = {
        "last_round": str(latest["round_id"]),
        "finished_at": as_aware_utc(latest["ended_at"]).isoformat(),
        "passed": len(out.passed),
        "failed": list(out.failed),
        "not_run": [check for check, _ in out.not_run],
    }
    return report, as_aware_utc(latest["started_at"])


async def run_pass() -> dict[str, Any]:
    if not settings.security_canary_enabled:
        return {"skipped": "disabled"}
    org = settings.security_canary_org
    if not org:
        return {"skipped": "org_unset"}  # Health warns security_canary_org_unset
    refused = await org_registry.work_refused()
    if not org_registry.takes_work(org, refused):
        return {"skipped": "org_elsewhere"}
    last, started_at = await _last(org)
    interval = timedelta(seconds=settings.security_canary_interval_s)
    if started_at is not None and utc_now() - started_at < interval:
        return {"skipped": "not_due", **last}
    round_id, started = await app.start_or_attach(org)
    return {"round_id": round_id, "started": started, **last}

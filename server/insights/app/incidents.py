"""ops.incidents: what is failing now, for any caller to poll.

A client that gets errors, or answers it cannot trust, asks here whether Loom is in an
incident. The answer comes from what the server already keeps: its readiness checks,
the outcome of the provider calls it made (`provider_health`), the workers' failure
streaks (`loom.worker_status`) and the caller's org's request failures
(`loom_telemetry.sli_minute`). Nothing names another org: a provider or worker incident
carries an error's kind, never its text, and the request counts are the caller's org's.
A source that cannot be read within a readiness check's bound
(`readiness_check_timeout_s`) is named in the answer's `degraded`; the others still
answer, so the op answers during a ClickHouse outage too.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

from server.insights.api.models_ops import OpsIncident, OpsIncidentsInput, OpsIncidentsOutput
from server.insights.store import ops as ops_store
from server.observability import degradations, provider_health
from server.settings import settings

# not a setting: the bound the output model documents
MAX_INCIDENTS = 20
# not a setting: a day holds the last pass of every worker that runs at least daily
_WORKER_SCAN_HOURS = 24


def _line(text: object) -> str:
    return " ".join(str(text).split())[:200]


async def _readiness() -> list[OpsIncident]:
    """A failing readiness check: required ones stop this server taking traffic."""
    from server.core import readiness

    try:
        state = await readiness.evaluate()
    except Exception as e:  # noqa: BLE001 — an unread source is noted; the others answer
        degradations.note("ops.incidents", "readiness_unread", e, health=False)
        return []
    return [
        OpsIncident(
            kind="readiness",
            subject=name,
            severity="error" if name in state.required else "warn",
            detail=_line(check.reason or "failing"),
        )
        for name, check in state.checks.items()
        if not check.ok
    ]


def _providers(window_s: float) -> list[OpsIncident]:
    """A provider whose last call this server made failed within the window. `/v1/health`
    shows the same entries without a token, so the detail is what it shows."""
    out: list[OpsIncident] = []
    for name, entry in provider_health.status()["providers"].items():
        age = entry.get("last_error_age_s")
        if not entry.get("failing") or age is None or age > window_s:
            continue
        out.append(
            OpsIncident(
                kind="provider",
                subject=str(name),
                severity="warn",
                detail=_line(entry.get("last_error") or "failing"),
                age_s=age,
            )
        )
    return out


def _age_s(value: Any) -> float | None:
    if not isinstance(value, datetime) or value.year < 2000:
        return None
    at = value if value.tzinfo else value.replace(tzinfo=UTC)
    return round(max(0.0, (datetime.now(UTC) - at).total_seconds()), 1)


async def _workers() -> list[OpsIncident]:
    """A worker whose freshest pass left a failure streak at the supervisor's alert
    threshold, from whichever process ran it."""
    from server.workers import status_store
    from server.workers.supervisor import _ALERT_THRESHOLD

    try:
        async with asyncio.timeout(settings.readiness_check_timeout_s):
            rows = await status_store.failing_streaks(_ALERT_THRESHOLD, _WORKER_SCAN_HOURS)
    except Exception as e:  # noqa: BLE001 — an unread source is noted; the others answer
        degradations.note("ops.incidents", "workers_unread", e, health=False)
        return []
    out: list[OpsIncident] = []
    for r in rows:
        streak = int(r.get("consecutive_failures") or 0)
        kind = str(r.get("error_class") or "")
        out.append(
            OpsIncident(
                kind="worker",
                subject=str(r.get("worker") or ""),
                severity="warn",
                detail=_line(f"{streak} failed passes in a row" + (f" ({kind})" if kind else "")),
                age_s=_age_s(r.get("last_finished")),
            )
        )
    return out


async def _requests(org: str, minutes: int) -> list[OpsIncident]:
    """An SLO class of the org's calls whose server-side failures reach the share."""
    if not org or org == "*":
        return []  # no single org to read: an org-wide token that named none
    try:
        async with asyncio.timeout(settings.readiness_check_timeout_s):
            rows = await ops_store.request_errors_by_class(org, minutes)
    except Exception as e:  # noqa: BLE001 — an unread source is noted; the others answer
        degradations.note("ops.incidents", "requests_unread", e, health=False)
        return []
    out: list[OpsIncident] = []
    for r in rows:
        total, failed = int(r.get("requests") or 0), int(r.get("server_errors") or 0)
        if total < settings.ops_incidents_min_requests:
            continue
        if failed / total < settings.ops_incidents_error_share:
            continue
        out.append(
            OpsIncident(
                kind="requests",
                subject=str(r.get("slo_class") or ""),
                severity="error",
                detail=f"{failed} of {total} calls failed on the server in {minutes} min",
            )
        )
    return out


async def handle_ops_incidents(input: OpsIncidentsInput) -> OpsIncidentsOutput:
    """The current incidents, errors first."""
    minutes = settings.ops_incidents_window_minutes
    ready, workers, requests = await asyncio.gather(
        _readiness(), _workers(), _requests(input.org, minutes)
    )
    incidents = [*ready, *_providers(minutes * 60.0), *workers, *requests]
    incidents.sort(key=lambda i: (i.severity != "error", i.kind, i.subject))
    return OpsIncidentsOutput(
        status="degraded" if incidents else "ok",
        incidents=incidents[:MAX_INCIDENTS],
        window_minutes=minutes,
    )

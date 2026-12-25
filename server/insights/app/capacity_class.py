"""The deployment against the capacity class a platform admin declared for it: the
`capacity_class` check of `ops.health`, and the readiness check of the same name whose
failure `ops.incidents` lists as the class-bound incident."""

from __future__ import annotations

import logging

from server.core import capacity_class, readiness
from server.core.ch import get_client
from server.core.repo_base import _CHClient
from server.insights.api.models_ops import OpsHealthCheck
from server.insights.app.ops import _probe_error
from server.insights.store import ops as ops_store
from server.settings import settings

log = logging.getLogger(__name__)


async def judge_now(ch: _CHClient) -> capacity_class.Judgement:
    """The deployment's size against `capacity_class`, read now."""
    seen = await ops_store.capacity_class_reading(ch=ch)
    return capacity_class.judge(settings.capacity_class, seen)


async def health_check(ch: _CHClient) -> OpsHealthCheck:
    """`warn` past 80% of the admitted class's bound, naming the run the next class
    needs; `ok` within it and with no class admitted. Every count in it is the
    deployment's: no org's name or row."""
    try:
        j = await judge_now(ch)
    except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
        return OpsHealthCheck(
            name="capacity_class",
            status="fail",
            detail=_probe_error("capacity class", e),
            repair="check SELECT on system.parts and loom.namespaces",
        )
    warn = capacity_class.warns(j)
    return OpsHealthCheck(
        name="capacity_class",
        status="warn" if warn else "ok",
        detail=capacity_class.detail(j),
        data=capacity_class.summary(j),
        repair=capacity_class.next_run(j) if warn else "",
    )


async def readiness_check() -> readiness.CheckResult:
    """Failing past 80% of the admitted class's bound, with the incident text, which
    carries no count. Reported, never required: a deployment growing past its class
    still serves. With no class declared it reads nothing: no size warns then."""
    if not settings.capacity_class:
        return readiness.result(True, "")
    try:
        j = await judge_now(get_client())
    except Exception as e:  # noqa: BLE001 — an unread class is reported, never raised into readiness
        log.warning("capacity class not read: %s", type(e).__name__)
        return readiness.result(False, "capacity class not read")
    return readiness.result(not capacity_class.warns(j), capacity_class.incident_text(j))

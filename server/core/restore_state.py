"""The last restore's outcome, for readiness and `loom doctor`: `loom reconcile --apply`
writes it as the `last_restore` row of `loom.deployment_config`, and while that restore
missed its recovery target and no governance backup completed after it, the
`restore_recovery_target` check warns (reported, never required: the restore is done and
the operator's checklist is what remains).

Deployment-wide and without tenant data: times, the restored store, and the reasons the
report gives, which name stores and times, never a record's values.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from server.core import backup_points, deployment_config, readiness
from server.core.ch import get_client

ROW: Final = "last_restore"
CHECK: Final = "restore_recovery_target"
# The reasons a row keeps; the report holds them all.
REASONS_KEPT: Final = 10


async def record(
    ch: Any,
    *,
    at: datetime,
    restored: str,
    points: Mapping[str, datetime],
    met: bool,
    reasons: Sequence[str],
) -> None:
    """The restore that ran at `at` from `points`, and whether it met its recovery target."""
    await deployment_config.write_named(
        ch,
        ROW,
        {
            "at": at.isoformat(),
            "restored": restored,
            "points": {group: point.isoformat() for group, point in points.items()},
            "recovery_target_met": met,
            "reasons": list(reasons[:REASONS_KEPT]),
        },
        published_by="loom-reconcile",
    )


def missed_at(row: Mapping[str, Any] | None) -> datetime | None:
    """When the recorded restore ran, if it missed its recovery target; else None."""
    if not row or row.get("recovery_target_met", True):
        return None
    try:
        at = datetime.fromisoformat(str(row.get("at")))
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def warning(row: Mapping[str, Any], at: datetime) -> str:
    reasons = row.get("reasons") or ["no reason recorded"]
    return f"recovery target not met for the restore at {at.isoformat()}: {reasons[0]}"


async def check() -> readiness.CheckResult:
    """Fails, as a reported check, while the last restore missed its recovery target and no
    governance backup completed after it."""
    ch = get_client()
    row = await deployment_config.read_named(ch, ROW)
    at = missed_at(row)
    if row is None or at is None:
        return readiness.CheckResult(True)
    newer = await backup_points.first_completed("governance", after=at.replace(tzinfo=None), ch=ch)
    return readiness.result(newer is not None, warning(row, at))


def register() -> None:
    readiness.register(CHECK, check, required=False, ttl_s=60.0)

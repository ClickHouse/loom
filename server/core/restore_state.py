"""The last restore of each store, for readiness and `loom doctor`: `loom reconcile --apply`
writes its outcome as the store's row of `loom.deployment_config` (`last_restore:clickhouse`,
`last_restore:postgres`), and while either restore missed its recovery target and no
governance backup completed after it, the `restore_recovery_target` check warns (reported,
never required: the restore is done and the operator's checklist is what remains). A row per
store, since a restore of both stores is reconciled one store at a time: the second run
keeps the first one's outcome.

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
STORES: Final = ("clickhouse", "postgres")
CHECK: Final = "restore_recovery_target"
# The reasons a row keeps; the report holds them all.
REASONS_KEPT: Final = 10


def row_name(restored: str) -> str:
    """The row of the last restore of the `restored` store."""
    return f"{ROW}:{restored}"


async def record(
    ch: Any,
    *,
    at: datetime,
    restored: str,
    points: Mapping[str, datetime],
    met: bool,
    reasons: Sequence[str],
) -> None:
    """The restore of `restored` that ran at `at` from `points`, and whether it met its
    recovery target."""
    await deployment_config.write_named(
        ch,
        row_name(restored),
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
    restored = row.get("restored", "a store")
    return (
        f"recovery target not met for the restore of {restored} at {at.isoformat()}: {reasons[0]}"
    )


async def check() -> readiness.CheckResult:
    """Fails, as a reported check, while the last restore of either store missed its
    recovery target and no governance backup completed after it."""
    ch = get_client()
    for store in STORES:
        row = await deployment_config.read_named(ch, row_name(store))
        if row is None or (at := missed_at(row)) is None:
            continue
        after = at.replace(tzinfo=None)
        if await backup_points.first_completed("governance", after=after, ch=ch) is None:
            return readiness.result(False, warning(row, at))
    return readiness.CheckResult(True)


def register() -> None:
    readiness.register(CHECK, check, required=False, ttl_s=60.0)

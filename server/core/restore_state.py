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
    """When the recorded restore ran, if it missed its recovery target; else None. A time
    `record` did not write raises, which the readiness check and the doctor line report."""
    if not row or row.get("recovery_target_met", True):
        return None
    at = datetime.fromisoformat(str(row.get("at")))
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def missed(rows: Mapping[str, Mapping[str, Any] | None]) -> dict[str, datetime]:
    """When each recorded restore that missed its recovery target ran, by store."""
    return {store: at for store, row in rows.items() if (at := missed_at(row)) is not None}


def warning(row: Mapping[str, Any], at: datetime) -> str:
    reasons = row.get("reasons") or ["no reason recorded"]
    restored = row.get("restored", "a store")
    return (
        f"recovery target not met for the restore of {restored} at {at.isoformat()}: {reasons[0]}"
    )


def verdict(
    rows: Mapping[str, Mapping[str, Any] | None], later: Mapping[str, bool]
) -> tuple[bool, str]:
    """The readiness check's and the doctor line's answer from the last restore of each
    store (`rows`, None where there is none) and, for each that missed its recovery target,
    whether a governance backup completed after it (`later`): a warning while one did not,
    else what holds."""
    quiet: list[str] = []
    for store, row in rows.items():
        if row is None:
            continue
        if (at := missed_at(row)) is None:
            quiet.append(f"the restore of {store} at {row.get('at')} met its recovery target")
        elif not later.get(store):
            return False, warning(row, at)
        else:
            quiet.append(
                f"a governance backup completed after the restore of {store} at {at.isoformat()}"
            )
    return True, "; ".join(quiet) or "no restore recorded"


async def check() -> readiness.CheckResult:
    """Fails, as a reported check, while the last restore of either store missed its
    recovery target and no governance backup completed after it."""
    ch = get_client()
    rows = {store: await deployment_config.read_named(ch, row_name(store)) for store in STORES}
    later: dict[str, bool] = {}
    for store, at in missed(rows).items():
        after = at.replace(tzinfo=None)
        later[store] = (
            await backup_points.first_completed("governance", after=after, ch=ch) is not None
        )
    return readiness.result(*verdict(rows, later))

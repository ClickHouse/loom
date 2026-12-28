"""Every statement on `loom.backup_points`, the record of the native backups `loom backup
run` takes (`server/cli/backup.py`): one `running` row when a backup of a group starts at
its point, then one `completed` or `failed` row with the same (table_group, point). A read
takes argMax(status, finished_at) on that pair, and only the rows of the three table groups.
`loom restore-drill record` adds one `drill` row per restore drill (`server/cli/restore_drill.py`),
`completed` for a drill that passed and `failed` for one that did not, which only the drill
reads take.

Deployment-wide and without tenant data, like `loom.instances`.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from server.core.backup_groups import (
    GROUPS,
    RUNNING_STALE,
    Group,
    HeadRow,
    RestorableSet,
    restorable_set,
)
from server.core.ch import decision_settings
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.core.retention_stamps import EPOCH, read_time

TABLE: Final = "loom.backup_points"
PointStatus = Literal["completed", "failed", "running"]
# The table group of a restore drill's row.
DRILL: Final = "drill"

# One (table_group, point) per row with its last status and detail.
_LAST: Final = """
    SELECT table_group, point, argMax(status, finished_at) AS s,
           argMax(detail, finished_at) AS detail, argMax(base_point, finished_at) AS base,
           argMax(destination_digest, finished_at) AS digest
    FROM loom.backup_points
    WHERE table_group IN ('governance', 'memory', 'content')
    GROUP BY table_group, point
"""

# The restorable set's input: one row per (table_group, schema_head). Its times are
# rendered in UTC whatever the session's time zone: the doctor and the gauge probe read it
# through clients of their own, and measure ages against the UTC clock.
RESTORABLE_SQL: Final = f"""
SELECT table_group, head, toTimeZone(maxIf(point, s = 'completed'), 'UTC') AS newest,
       countIf(s = 'completed') AS completed, toTimeZone(min(point), 'UTC') AS oldest
FROM (
    SELECT table_group, point, s, JSONExtractUInt(detail, 'schema_head') AS head
    FROM ({_LAST})
)
GROUP BY table_group, head
"""

# A backup still running: a table's restamp pauses while one of its group runs. A row
# older than RUNNING_STALE is a run that ended without recording its end.
RUNNING_SQL: Final = f"""
SELECT count() AS n FROM ({_LAST})
WHERE s = 'running' AND point >= now64(3) - INTERVAL {int(RUNNING_STALE.total_seconds())} SECOND
  AND table_group = {{g:String}}
"""

# The newest restore drill recorded, by its end; no row with none.
_LATEST_DRILL: Final = """FROM loom.backup_points
WHERE table_group = 'drill'
ORDER BY finished_at DESC
LIMIT 1
"""
# Its end is rendered in UTC, as `RESTORABLE_SQL`'s times are.
LATEST_DRILL_SQL: Final = (
    f"SELECT status, toTimeZone(finished_at, 'UTC') AS finished_at, detail {_LATEST_DRILL}"
)
# Its status alone, which the alert's gauge reads: no detail to parse.
LATEST_DRILL_STATUS_SQL: Final = f"SELECT status {_LATEST_DRILL}"

# The oldest replay start of a completed backup a restore could still take: the point, or
# the creation of the oldest mutation in flight while it was taken.
REPLAY_START_SQL: Final = f"""
SELECT count() AS n,
       min(least(point, ifNull(parseDateTime64BestEffortOrNull(
           JSONExtractString(detail, 'in_flight_since'), 3), point))) AS oldest
FROM ({_LAST})
WHERE s = 'completed' AND point >= now64(3) - toIntervalDay({{lock_days:UInt32}})
"""

# A group's first completed point at or after a UTC time; `loom doctor` sends it over HTTP
# too, with no session time zone, so the parameter names its own.
FIRST_COMPLETED_SQL: Final = f"""
SELECT count() AS n, min(point) AS p FROM ({_LAST})
WHERE table_group = {{g:String}} AND s = 'completed' AND point >= {{after:DateTime64(3, 'UTC')}}
"""


@dataclass(frozen=True)
class PointRow:
    """One row of a backup attempt, as `record` writes it."""

    table_group: str
    point: datetime
    started_at: datetime
    finished_at: datetime
    status: PointStatus
    base_point: datetime = EPOCH
    destination_digest: str = ""
    probe_differing: int = 0
    actor: str = ""
    detail: Mapping[str, Any] = field(default_factory=dict)

    def row(self) -> dict[str, Any]:
        return {
            "table_group": self.table_group,
            "point": self.point,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "base_point": self.base_point,
            "destination_digest": self.destination_digest,
            "probe_differing": self.probe_differing,
            "actor": self.actor,
            "detail": json.dumps(dict(self.detail), sort_keys=True, default=str),
        }


@dataclass(frozen=True)
class Attempt:
    """A (table_group, point) with its last status and detail."""

    table_group: Group
    point: datetime
    status: PointStatus
    base_point: datetime
    destination_digest: str
    detail: Mapping[str, Any]


@dataclass(frozen=True)
class Drill:
    """The newest restore drill: whether it passed, when it ended, and its report without
    the per-scope maps (`loom restore-drill record`)."""

    passed: bool
    finished_at: datetime
    detail: Mapping[str, Any]


async def record(row: PointRow, *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert(TABLE, [row.row()], settings={"async_insert": 0})


def _time(value: Any) -> datetime:
    """A time as a client reads it, or as JSON text (the doctor's HTTP read), as naive
    UTC: an aware one is converted, a naive one is UTC already."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return to_naive_utc(value) if isinstance(value, datetime) else EPOCH


def head_rows(rows: Iterable[Mapping[str, Any]]) -> list[HeadRow]:
    """`RESTORABLE_SQL`'s rows; a group outside GROUPS is left out."""
    return [
        HeadRow(
            table_group=r["table_group"],
            head=int(r["head"] or 0),
            newest_completed=_time(r["newest"]) if int(r["completed"] or 0) else None,
            oldest=_time(r["oldest"]),
        )
        for r in rows
        if r["table_group"] in GROUPS
    ]


def drill_of(rows: Iterable[Mapping[str, Any]]) -> Drill | None:
    """`LATEST_DRILL_SQL`'s row, or None with no drill recorded."""
    for r in rows:
        detail = r.get("detail") or ""
        return Drill(
            passed=r["status"] == "completed",
            finished_at=_time(r["finished_at"]),
            detail=json.loads(detail) if detail else {},
        )
    return None


async def restorable(ch: _CHClient | None = None) -> RestorableSet:
    """The newest backups `loom backup restore` can take together (`restorable_set`)."""
    ch = ch or _default_client()
    return restorable_set(head_rows(await ch.query_all(RESTORABLE_SQL)))


async def backup_running(group: Group, *, ch: _CHClient | None = None) -> bool:
    """Whether a backup of `group` started within RUNNING_STALE and recorded no end."""
    ch = ch or _default_client()
    row = await ch.query_one(RUNNING_SQL, params={"g": group})
    return bool(int((row or {}).get("n") or 0))


def _attempt(r: Mapping[str, Any]) -> Attempt:
    detail = r.get("detail") or ""
    return Attempt(
        table_group=r["table_group"],
        point=read_time(r["point"]),
        status=r["s"],
        base_point=read_time(r.get("base")),
        destination_digest=str(r.get("digest") or ""),
        detail=json.loads(detail) if detail else {},
    )


async def attempts(
    group: Group, status: PointStatus, *, since: datetime = EPOCH, ch: _CHClient | None = None
) -> list[Attempt]:
    """The group's attempts with a point at or after `since` whose last status is
    `status`, newest point first."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT * FROM ({_LAST}) WHERE table_group = {{g:String}} AND s = {{s:String}}"
        " AND point >= {since:DateTime64(3)} ORDER BY point DESC",
        params={"g": group, "s": status, "since": since},
    )
    return [_attempt(r) for r in rows]


async def open_running(*, ch: _CHClient | None = None) -> list[Attempt]:
    """Every attempt whose last status is `running`, of any age."""
    ch = ch or _default_client()
    rows = await ch.query_all(f"SELECT * FROM ({_LAST}) WHERE s = 'running' ORDER BY point")
    return [_attempt(r) for r in rows]


async def first_completed(
    group: Group, *, after: datetime, ch: _CHClient | None = None
) -> datetime | None:
    """The group's first completed point at or after `after` (naive UTC)."""
    ch = ch or _default_client()
    row = await ch.query_one(FIRST_COMPLETED_SQL, params={"g": group, "after": after})
    return read_time(row["p"]) if row and int(row.get("n") or 0) else None


async def oldest_replay_start(lock_days: int, *, ch: _CHClient | None = None) -> datetime | None:
    """The oldest replay start of a completed backup younger than `lock_days`; None when
    there is none, and then no restore of Loom's own backups is possible. It decides which
    journal keys are destroyed, so it reads with the condition cache off."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        REPLAY_START_SQL, params={"lock_days": lock_days}, settings=decision_settings()
    )
    row = rows[0] if rows else {}
    return read_time(row["oldest"]) if int(row.get("n") or 0) else None


async def migration_head(ch: _CHClient | None = None) -> int:
    """The number of the newest file in the migration ledger: the schema a backup holds."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT max(toUInt32OrZero(extract(filename, '^([0-9]+)_'))) AS head"
        " FROM loom._migrations FINAL"
    )
    return int((row or {}).get("head") or 0)

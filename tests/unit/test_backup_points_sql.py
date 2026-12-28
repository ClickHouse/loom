"""The decisions read from `loom.backup_points`, run on clickhouse-local against the real
table: the oldest replay start the governance journal's key retirement measures from
(`backup_points.oldest_replay_start`, `governance_journal_keys.retire_data_keys`), and
whether a backup of a table group runs (`backup_points.backup_running`), which pauses the
retention restamp of that group's tables, and the attempts a run picks its base from
(`backup_points.attempts`). Each attempt is written as `loom backup run` writes it: a
`running` row at its point, then its ending row."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import backup_points
from server.core import governance_journal_store as journal_store
from server.core.backup_groups import FULL_EVERY, GROUPS
from server.core.backup_points import PointRow, PointStatus
from server.core.datetimes import iso_utc_ms, naive_utc_now_seconds
from server.core.governance_journal_keys import retire_data_keys
from server.settings import settings
from tests.fixtures.governance import MemoryJournalStore
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


async def _attempt(
    ch: Any,
    group: str,
    point: datetime,
    *statuses: PointStatus,
    in_flight_since: datetime | None = None,
) -> None:
    """One attempt of `group` at `point`, a row per status a second apart. Only an ending
    row carries the start of the oldest mutation in flight, as text or null."""
    for n, status in enumerate(statuses):
        ending = status != "running"
        since = iso_utc_ms(in_flight_since) if in_flight_since else None
        row = PointRow(
            group,
            point,
            started_at=point,
            finished_at=point + timedelta(seconds=n),
            status=status,
            detail={"in_flight_since": since} if ending else {},
        )
        await backup_points.record(row, ch=ch)


async def test_the_replay_start_is_the_oldest_of_the_completed_backups_younger_than_the_lock(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("backup_points"))
    now = naive_utc_now_seconds()

    def ago(days: int) -> datetime:
        return now - timedelta(days=days)

    assert await backup_points.oldest_replay_start(730, ch=ch) is None
    # None of these can be restored: a drill's row, a backup older than the lock, a run
    # that failed and one that never recorded its end.
    await _attempt(ch, "drill", ago(600), "completed")
    await _attempt(ch, "content", ago(731), "running", "completed")
    await _attempt(ch, "governance", ago(650), "running", "failed")
    await _attempt(ch, "memory", ago(640), "running")
    assert await backup_points.oldest_replay_start(730, ch=ch) is None
    # No TTL removed a backup 500 days old under a 730-day lock; with no mutation in flight
    # its replay starts at its point.
    await _attempt(ch, "memory", ago(500), "running", "completed")
    assert await backup_points.oldest_replay_start(730, ch=ch) == ago(500)
    # A replay starts at the oldest mutation in flight while the backup was taken, which
    # only the ending row records.
    await _attempt(ch, "governance", ago(498), "running", "completed", in_flight_since=ago(503))
    assert await backup_points.oldest_replay_start(730, ch=ch) == ago(503)
    # The lock is measured from each backup's point, not from its replay start.
    assert await backup_points.oldest_replay_start(499, ch=ch) == ago(503)
    assert await backup_points.oldest_replay_start(497, ch=ch) is None


async def test_the_keys_of_the_months_before_the_oldest_replay_start_are_destroyed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, ddl("backup_points"))
    now = naive_utc_now_seconds()
    # The lock reaches back to 1 March 2026 whenever the test runs.
    lock_days = (now - datetime(2026, 3, 1)).days
    monkeypatch.setattr(settings, "governance_journal_object_lock_days", lock_days)
    await _attempt(ch, "content", datetime(2026, 2, 10), "running", "completed")
    await _attempt(ch, "drill", datetime(2026, 3, 15), "completed")
    await _attempt(ch, "governance", datetime(2026, 3, 20), "running", "failed")
    may = datetime(2026, 5, 3)
    await _attempt(ch, "memory", may, "running", "completed", in_flight_since=datetime(2026, 4, 30))
    await _attempt(ch, "governance", datetime(2026, 6, 1), "running", "completed")
    assert await backup_points.oldest_replay_start(lock_days, ch=ch) == datetime(2026, 4, 30)
    store = MemoryJournalStore()
    for period in ("2026-02", "2026-03", "2026-04", "2026-05"):
        store.objects[journal_store.DATA_KEYS + period] = b"sealed"

    async def retire() -> list[str]:
        return await retire_data_keys(store, ch=ch, now=now, margin=timedelta(minutes=10))

    # The replay from 30 April opens records appended in April, never one from March.
    assert await retire() == ["2026-02", "2026-03"]
    assert await store.data_key_periods() == ["2026-04", "2026-05"]
    assert await retire() == []


async def test_a_backup_runs_while_its_newest_row_is_a_recent_running_one(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("backup_points"))
    now = naive_utc_now_seconds()
    # A drill, a run that ended, and one that started longer ago than RUNNING_STALE.
    await _attempt(ch, "drill", now - timedelta(minutes=5), "running")
    await _attempt(ch, "memory", now - timedelta(minutes=20), "running", "failed")
    await _attempt(ch, "content", now - timedelta(hours=13), "running")
    assert [g for g in GROUPS if await backup_points.backup_running(g, ch=ch)] == []
    await _attempt(ch, "content", now - timedelta(hours=2), "running")
    assert [g for g in GROUPS if await backup_points.backup_running(g, ch=ch)] == ["content"]


async def test_the_attempts_read_stops_at_its_bound_newest_first(tmp_path: Path) -> None:
    """A run's base is at most FULL_EVERY old, so it reads the group's attempts from there
    on: an older one, another group's and one whose last status differs are left out."""
    ch = KeptCH(tmp_path, ddl("backup_points"))
    now = naive_utc_now_seconds()
    for days in (9, 7, 2):
        await _attempt(ch, "memory", now - timedelta(days=days), "running", "completed")
    await _attempt(ch, "memory", now - timedelta(days=1), "running", "failed")
    await _attempt(ch, "content", now - timedelta(days=1), "running", "completed")
    since = now - FULL_EVERY
    read = await backup_points.attempts("memory", "completed", since=since, ch=ch)
    assert [(a.table_group, a.point) for a in read] == [
        ("memory", now - timedelta(days=2)),
        ("memory", now - timedelta(days=7)),
    ]

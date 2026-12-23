"""The restorable set across a migration, on a database pair of the test's own
(`_backup_database.own_database`): `loom backup run` records each group's point at the
migration head the ledger reads, and `backup_points.restorable` reads the newest head at
which every group has a completed backup.

A restore takes paths of one head. After a migration applied once every group was backed
up, the governance and memory backups are at the new head while content's is not, so the
restorable set keeps the old head, ages those groups from their points there and names
content behind it, until the content backup at the new head completes. That backup holds
the table the migration created."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from server.core import backup_points
from server.core.backup_groups import GROUPS, parse_path
from server.core.paths import MIGRATIONS_DIR
from tests.integration._backup_database import OwnDatabase, own_database  # noqa: F401 — a fixture

pytestmark = [pytest.mark.recovery]


def _points(paths: dict[str, str]) -> dict[str, object]:
    return {group: parse_path(path).point for group, path in paths.items()}


@pytest.mark.asyncio
async def test_the_restorable_head_waits_for_the_content_backup_after_a_migration(
    own_database: OwnDatabase,  # noqa: F811 — the fixture
    tmp_path: Path,
) -> None:
    own, ch = own_database, own_database.ch
    old = await backup_points.migration_head(ch)
    first = await asyncio.to_thread(own.backup_run, *GROUPS)
    reading = await backup_points.restorable(ch)
    assert (reading.head, reading.newest_head, reading.behind) == (old, old, ())
    assert reading.points == _points(first)

    # This build's migrations and one more after them.
    for path in MIGRATIONS_DIR.glob("*.sql"):
        (tmp_path / path.name).symlink_to(path)
    new = old + 1
    (tmp_path / f"{new}_it_backup_head.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom.it_backup_head (x UInt8) ENGINE = MergeTree ORDER BY x;\n"
    )
    migrated = await asyncio.to_thread(own.loom, "migrate", "--migrations-dir", str(tmp_path))
    assert migrated.returncode == 0, migrated.stdout + migrated.stderr
    assert await backup_points.migration_head(ch) == new

    later = await asyncio.to_thread(own.backup_run, "governance", "memory")
    assert {parse_path(path).head for path in later.values()} == {new}
    reading = await backup_points.restorable(ch)
    assert (reading.head, reading.newest_head, reading.behind) == (old, new, ("content",))
    assert reading.points == _points(first)

    content = await asyncio.to_thread(own.backup_run, "content")
    reading = await backup_points.restorable(ch)
    assert (reading.head, reading.newest_head, reading.behind) == (new, new, ())
    assert reading.points == _points(later | content)
    (done,) = [
        a
        for a in await backup_points.attempts("content", "completed", ch=ch)
        if a.detail["path"] == content["content"]
    ]
    assert "loom.it_backup_head" in done.detail["tables"]

"""A native BACKUP after a retention restamp, taken as the backup page says
(docs/operations/backup-and-recovery.md, "Patch parts and a native backup"). The
restamp's lightweight UPDATE leaves a patch part, which BACKUP does not copy, so the
page folds the patches into the parts first: the restored table then holds the stamps
the live one answers.

The table is a scratch copy of `loom.documents`, which carries the block-number
columns a patch part names its rows by, backed up to the `backups` disk that
`dev/ci_start_clickhouse.sh` mounts. Skips without LOOM_CH_HOST, without that disk, and
where the restamp writes no patch part (lightweight updates off)."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.domain.retention_restamp import Entry, Statement
from server.erasure.store.retention_restamp import lightweight_update, restamp_sql
from server.storage import retention_state
from tests.integration._resources import unique_org

pytestmark = [
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST"),
        reason="LOOM_CH_HOST not set — integration tests require a live CH",
    ),
    pytest.mark.oldest_clickhouse,
]

_STAMPS = "cityHash64(retention_days, org_retention_days, warm_days)"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def scratch(ch: Any) -> AsyncIterator[str]:
    """A table created from `loom.documents`' DDL; it and its restore are dropped."""
    if not await ch.query_one("SELECT name FROM system.disks WHERE name = 'backups'"):
        pytest.skip("this ClickHouse has no 'backups' disk (dev/clickhouse-ci/backups.xml)")
    table = f"backup_it_{uuid.uuid4().hex[:8]}"
    ddl = (await ch.query_one("SHOW CREATE TABLE loom.documents"))["statement"]
    await ch.execute(ddl.replace("loom.documents", f"loom.{table}", 1))
    try:
        lightweight = await retention_state.lightweight_tables(ch)
        if retention_state.rewrite_path(f"loom.{table}", lightweight):
            pytest.skip("a restamp of this table is a mutation here: it writes no patch part")
        yield table
    finally:
        for name in (table, f"{table}_restored"):
            await ch.execute(f"DROP TABLE IF EXISTS loom.{name} SYNC")


async def _restamp(ch: Any, table: str, org: str, days: int) -> None:
    """The restamp worker's statement for namespace `eng` of `org`, at `days`."""
    statement = Statement((Entry(org, "eng", naive_utc_now(), days),))
    set_clause, where, params = restamp_sql(statement, retention=True, warm=False)
    await lightweight_update(table, set_clause, where, params, ch=ch)


async def _patched_tables(ch: Any) -> set[str]:
    rows = await ch.query_all(
        "SELECT table FROM system.parts WHERE database = 'loom' AND active"
        " AND startsWith(name, 'patch-') GROUP BY table"
    )
    return {r["table"] for r in rows}


async def _patched_since(ch: Any, since: datetime) -> set[str]:
    rows = await ch.query_all(
        "SELECT table, name FROM system.parts WHERE database = 'loom' AND active"
        " AND startsWith(name, 'patch-') AND modification_time >= {since:DateTime}",
        params={"since": since},
    )
    return {r["table"] for r in rows}


async def _stamps_per_part(ch: Any, table: str, apply: int) -> dict[str, int]:
    rows = await ch.query_all(
        f"SELECT _part, sum({_STAMPS}) AS stamps FROM {table}"
        f" GROUP BY _part ORDER BY _part SETTINGS apply_patch_parts = {apply}"
    )
    return {r["_part"]: int(r["stamps"]) for r in rows}


async def _days(ch: Any, table: str) -> list[int]:
    rows = await ch.query_all(f"SELECT DISTINCT retention_days AS d FROM {table} ORDER BY d")
    return [int(r["d"]) for r in rows]


@pytest.mark.asyncio
async def test_a_backup_after_the_fold_restores_the_restamped_stamps(ch: Any, scratch: str) -> None:
    table = f"loom.{scratch}"
    org = unique_org("backup")
    await ch.execute(
        f"INSERT INTO {table} (org, namespace, source_uri, content, version, retention_days)"
        " SELECT {org:String}, 'eng', concat('doc://', toString(number)), 'a document', 1, 30"
        " FROM numbers(5)",
        params={"org": org},
        settings={"async_insert": 0},
    )
    # No merge applies the patch before the fold does.
    await ch.execute(f"SYSTEM STOP MERGES {table}")
    await _restamp(ch, table, org, 90)
    assert await _days(ch, table) == [90]

    # The page's steps. modification_time counts whole seconds: the second between the
    # restamp and step 1 keeps that patch part out of step 6.
    await asyncio.sleep(1)
    since = (await ch.query_one("SELECT now() AS t"))["t"]
    assert scratch in await _patched_tables(ch)
    # Step 4's check tells the unfolded patch apart.
    assert await _stamps_per_part(ch, table, 0) != await _stamps_per_part(ch, table, 1)
    await ch.execute(f"SYSTEM START MERGES {table}")
    await ch.execute(f"ALTER TABLE {table} APPLY PATCHES SETTINGS mutations_sync = 2")
    base = await _stamps_per_part(ch, table, 0)
    assert base and base == await _stamps_per_part(ch, table, 1)
    await ch.execute(f"BACKUP TABLE {table} TO Disk('backups', '{scratch}')")
    assert scratch not in await _patched_since(ch, since)

    await ch.execute(f"RESTORE TABLE {table} AS {table}_restored FROM Disk('backups', '{scratch}')")
    assert await _days(ch, f"{table}_restored") == await _days(ch, table) == [90]

    # A restamp after step 1 is a patch part step 6 lists.
    await _restamp(ch, table, org, 120)
    assert scratch in await _patched_since(ch, since)

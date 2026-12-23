"""The composite reads table: the migration that adds it is the one the set waits for, it
holds the columns the store writes, keyed and versioned as the store reads it, and a
name's read keeps its pending and approved rows within its cap."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from server.core import ch
from server.knowledge.app.composites import COMPOSITES_MIGRATION
from server.knowledge.store import composites as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ROOT = Path(__file__).resolve().parents[2]
[MIGRATION] = sorted((ROOT / "schemas/migrations").glob("*_knowledge_composites.sql"))


def test_the_gate_names_the_migration_that_adds_the_table() -> None:
    assert int(MIGRATION.name.split("_", 1)[0]) == COMPOSITES_MIGRATION


def test_the_table_holds_the_stores_columns_keyed_by_name_and_digest() -> None:
    sql = MIGRATION.read_text()
    assert f"CREATE TABLE IF NOT EXISTS {store.TABLE}" in sql
    assert re.findall(r"^\s+`(\w+)`", sql, re.M) == list(store.COLUMNS)
    assert "ENGINE = ReplacingMergeTree(version)" in sql
    assert "ORDER BY (org, namespace, name, digest)" in sql
    assert sql.rstrip().endswith(
        "SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_names_read_keeps_its_live_rows_past_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = KeptCH(tmp_path, ddl("knowledge_composites"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    monkeypatch.setattr(store, "ROWS_MAX", 3)
    start = datetime(2031, 5, 7, 12, 0)

    def row(digest: str, state: store.State, minute: int) -> store.CompositeRow:
        return store.CompositeRow(
            org="acme",
            namespace="eng",
            name="blocker_fixes",
            digest=digest,
            description="Blocker issues and their fixes.",
            declaration="{}",
            state=state,
            set_at=start + timedelta(minutes=minute),
            approved_at=None,
            version=minute + 1,
        )

    # The approved version is the oldest: every later set superseded the one before it.
    supersede = [row(f"superseded{m}", "superseded", m) for m in range(1, 6)]
    await store.write([row("approved", "approved", 0), *supersede, row("pending", "pending", 6)])

    got = await store.rows("acme", "eng", "blocker_fixes")

    assert [r.digest for r in got] == ["pending", "approved", "superseded5"]

"""The composite reads table: the migration that adds it is the one the set waits for, it
creates the store's columns in order, keyed and versioned as the store reads it, a name's
read keeps its pending and approved rows within its cap, and the serving read takes the
approved rows of the names asked alone. The store's whole column list is held to
schema.sql in test_repository_column_sets_match_schema.py, since a later migration may
add a column this one does not create."""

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
START = datetime(2031, 5, 7, 12, 0)


def _row(
    digest: str,
    state: store.State,
    minute: int,
    *,
    namespace: str = "eng",
    name: str = "blocker_fixes",
) -> store.CompositeRow:
    return store.CompositeRow(
        org="acme",
        namespace=namespace,
        name=name,
        digest=digest,
        description="Blocker issues and their fixes.",
        declaration="{}",
        state=state,
        set_at=START + timedelta(minutes=minute),
        approved_at=None,
        version=minute + 1,
    )


def test_the_gate_names_the_migration_that_adds_the_table() -> None:
    assert int(MIGRATION.name.split("_", 1)[0]) == COMPOSITES_MIGRATION


def test_the_table_starts_with_the_stores_columns_keyed_by_name_and_digest() -> None:
    sql = MIGRATION.read_text()
    assert f"CREATE TABLE IF NOT EXISTS {store.TABLE}" in sql
    created = re.findall(r"^\s+`(\w+)`", sql, re.M)
    assert created and list(store.COLUMNS[: len(created)]) == created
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

    # The approved version is the oldest: every later set superseded the one before it.
    supersede = [_row(f"superseded{m}", "superseded", m) for m in range(1, 6)]
    await store.write([_row("approved", "approved", 0), *supersede, _row("pending", "pending", 6)])

    got = await store.rows("acme", "eng", "blocker_fixes")

    assert [r.digest for r in got] == ["pending", "approved", "superseded5"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_serving_read_takes_the_named_approved_rows_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = KeptCH(tmp_path, ddl("knowledge_composites"))
    monkeypatch.setattr(ch, "get_client", lambda: kept)
    await store.write(
        [
            _row("a1", "approved", 0, name="alpha"),
            _row("a2", "pending", 1, name="alpha"),
            _row("b1", "approved", 2, name="beta"),
            _row("c1", "approved", 3, name="gamma"),
            _row("d1", "approved", 4, namespace="ops", name="alpha"),
            _row("e1", "approved", 5, namespace="other", name="beta"),
        ]
    )

    async def served(*names: str) -> list[tuple[str, str]]:
        found = await store.serving("acme", ["eng", "ops"], names=names, cap=10)
        return [(r.namespace, r.digest) for r in found]

    assert await served() == [("eng", "a1"), ("eng", "b1"), ("eng", "c1"), ("ops", "d1")]
    assert await served("alpha", "gamma") == [("eng", "a1"), ("eng", "c1"), ("ops", "d1")]
    assert await served("delta") == []

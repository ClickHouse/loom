"""The composite reads table: the migration that adds it is the one the set waits for, and
it holds the columns the store writes, keyed and versioned as the store reads it."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.app.composites import COMPOSITES_MIGRATION
from server.knowledge.store import composites as store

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

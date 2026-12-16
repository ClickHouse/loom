"""The suggestion tables' fleet gate is the migration that creates them and the namespace
switch: renumbering the file moves the constant with it."""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.link_suggestions import MIGRATION


def test_the_gate_names_the_migration_that_made_the_table() -> None:
    made = [
        p.name
        for p in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.memory_suggestions\n" in p.read_text()
    ]
    assert made == [f"{MIGRATION:03d}_memory_suggestions.sql"]
    text = (MIGRATIONS_DIR / made[0]).read_text()
    for table in ("memory_suggestion_jobs", "memory_suggestion_rejections"):
        assert f"CREATE TABLE IF NOT EXISTS loom.{table}\n" in text
    assert "ADD COLUMN IF NOT EXISTS `link_suggestions` Nullable(Bool)" in text


def test_no_other_file_takes_the_number() -> None:
    taken = [p.name for p in MIGRATIONS_DIR.glob(f"{MIGRATION:03d}_*.sql")]
    assert taken == [f"{MIGRATION:03d}_memory_suggestions.sql"]

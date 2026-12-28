"""A default answer set waits for the migration that adds its column, on the ClickHouse
table and on the Postgres registry head: renumbering the file moves the constant with it."""

from __future__ import annotations

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION

NAME = f"{ANSWER_DEFAULTS_MIGRATION:03d}_namespace_answer_defaults.sql"


def test_the_gate_names_the_migration_that_adds_the_column() -> None:
    assert [p.name for p in MIGRATIONS_DIR.glob(f"{ANSWER_DEFAULTS_MIGRATION:03d}_*.sql")] == [NAME]
    statements = [
        line
        for line in (MIGRATIONS_DIR / NAME).read_text().splitlines()
        if line and not line.startswith("--")
    ]
    assert statements == [
        "ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `assistant_default_namespaces` "
        "Array(String) DEFAULT [];"
    ]


def test_the_registry_head_takes_the_column_too() -> None:
    added = [
        p.name
        for p in PG_MIGRATIONS_DIR.glob("*.sql")
        if "ADD COLUMN IF NOT EXISTS assistant_default_namespaces text[] NOT NULL DEFAULT '{}'"
        in p.read_text()
    ]
    assert added == [p.name for p in PG_MIGRATIONS_DIR.glob("*_namespace_answer_defaults.sql")]
    assert len(added) == 1

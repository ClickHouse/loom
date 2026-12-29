"""A table both memory authorities hold has the same columns in each: the ClickHouse
table in schemas/schema.sql, less the columns only ClickHouse keeps, is the Postgres
module's `COLUMNS`, less the columns only Postgres keeps, and the Postgres migrations
create each of those columns. A column added on one side fails here until the other
side carries it (its migration, row builder, reader and first-boot copy)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.knowledge.store import pg_sources
from server.memory.store import pg_record_schemas
from tests.unit import schema_ddl

PG_MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "pg_migrations"

# (ClickHouse table, Postgres columns, ClickHouse-only columns, Postgres-only columns),
# each one-sided column with its reason.
CASES = [
    (
        "memory_schemas",
        pg_record_schemas.COLUMNS,
        {},
        {
            "fields": "Postgres keeps a schema's fields in its row; ClickHouse in memory_schema_fields"
        },
    ),
    ("knowledge_sources", pg_sources.COLUMNS, {}, {}),
]
# The columns the Postgres migrations give `loom.knowledge_sources` that its store's
# `COLUMNS` leaves out, each with why.
SOURCES_POSTGRES_ONLY = {
    "org_cursor": "the org's hash the retirement worker's walk orders by, which ClickHouse "
    "computes in its query",
}

_CREATE = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.(\w+) \((.*?)\n\)", re.S)
_ALTER = re.compile(r"ALTER TABLE (?:IF EXISTS )?loom\.(\w+)\b(.*?);", re.S)
_CREATED = re.compile(r"^\s{4}(\w+) ", re.M)
_ADDED = re.compile(r"ADD COLUMN IF NOT EXISTS (\w+)")
_CONSTRAINTS = {"PRIMARY", "UNIQUE", "CONSTRAINT", "CHECK", "FOREIGN"}


@pytest.mark.parametrize(
    ("table", "pg_columns", "ch_only", "pg_only"), CASES, ids=[c[0] for c in CASES]
)
def test_both_authorities_hold_the_same_columns(
    table: str, pg_columns: tuple[str, ...], ch_only: dict[str, str], pg_only: dict[str, str]
) -> None:
    ch = set(schema_ddl.column_names(table)) - set(ch_only)
    assert ch == set(pg_columns) - set(pg_only)


@pytest.mark.parametrize(
    ("table", "pg_columns", "ch_only", "pg_only"), CASES, ids=[c[0] for c in CASES]
)
def test_each_one_sided_column_exists_and_says_why(
    table: str, pg_columns: tuple[str, ...], ch_only: dict[str, str], pg_only: dict[str, str]
) -> None:
    assert set(ch_only) <= set(schema_ddl.column_names(table))
    assert set(pg_only) <= set(pg_columns)
    assert all(why.strip() for why in (*ch_only.values(), *pg_only.values()))


def _postgres_columns(table: str) -> set[str]:
    """The columns the Postgres migrations give `loom.<table>`: those it is created with,
    and those later files add, each of an ALTER's ADD COLUMN clauses included."""
    found: set[str] = set()
    for path in sorted(PG_MIGRATIONS.glob("*.sql")):
        text = re.sub(r"--[^\n]*", "", path.read_text())
        for name, body in _CREATE.findall(text):
            if name == table:
                found |= set(_CREATED.findall(body)) - _CONSTRAINTS
        for name, body in _ALTER.findall(text):
            if name == table:
                found |= set(_ADDED.findall(body))
    return found


def test_the_postgres_migrations_create_the_source_registry_columns() -> None:
    """Fails when a column the Postgres source store reads and writes has no Postgres
    migration: a source's row would lose it on that authority."""
    assert _postgres_columns("knowledge_sources") == set(pg_sources.COLUMNS) | set(
        SOURCES_POSTGRES_ONLY
    )

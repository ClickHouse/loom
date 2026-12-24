"""A table both memory authorities hold has the same columns in each: the ClickHouse
table in schemas/schema.sql, less the columns only ClickHouse keeps, is the Postgres
module's `COLUMNS`, less the columns only Postgres keeps. A column added on one side
fails here until the other side carries it (its migration, row builder, reader and
first-boot copy)."""

from __future__ import annotations

import pytest

from server.memory.store import pg_record_schemas
from tests.unit import schema_ddl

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
]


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

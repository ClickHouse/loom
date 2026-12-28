"""`live_objects` is what a migration replay leaves.

`/v1/admin/schema.status` compares it with the service's tables. Counting
every CREATE any migration ever ran would make a view dropped by a later
migration read as permanently missing drift. `live_tables` is its tables
alone, which `loom backup restore`'s dry run lists at a backup's head."""

from __future__ import annotations

from pathlib import Path

from server.core.backup_groups import NOT_BACKED_UP
from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import live_objects, live_tables
from tests.unit.schema_ddl import tables


def test_a_drop_removes_what_an_earlier_file_created_in_numeric_order(tmp_path: Path) -> None:
    (tmp_path / "990_a.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom.t (x UInt8) ENGINE = Memory;\n"
        "CREATE MATERIALIZED VIEW IF NOT EXISTS loom.t_mv TO loom.t AS SELECT 1 AS x;\n"
    )
    # numeric order: 1000 runs after 990 even though it sorts first by name
    (tmp_path / "1000_b.sql").write_text(
        "-- DROP VIEW IF EXISTS loom.t;\nDROP VIEW IF EXISTS loom.t_mv;\n"
    )
    assert live_objects(tmp_path.glob("*.sql")) == {"t"}


def test_the_tables_alone_leave_views_and_other_databases_out(tmp_path: Path) -> None:
    (tmp_path / "990_a.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom.t (x UInt8) ENGINE = MergeTree ORDER BY x;\n"
        "CREATE TABLE IF NOT EXISTS gone (x UInt8) ENGINE = MergeTree ORDER BY x;\n"
        "CREATE TABLE IF NOT EXISTS loom_telemetry.m (x UInt8) ENGINE = MergeTree ORDER BY x;\n"
        "CREATE MATERIALIZED VIEW IF NOT EXISTS loom.t_mv TO loom.t AS SELECT 1 AS x;\n"
    )
    (tmp_path / "1000_b.sql").write_text("DROP TABLE IF EXISTS loom.gone;\n")
    assert live_tables(tmp_path.glob("*.sql")) == {"t"}


def test_a_replay_of_every_migration_leaves_the_tables_of_the_schema() -> None:
    # Only the migration runner's own tables, which no restore takes, differ.
    differ = live_tables(MIGRATIONS_DIR.glob("*.sql")) ^ tables()
    assert {f"loom.{t}" for t in differ} <= NOT_BACKED_UP.keys()

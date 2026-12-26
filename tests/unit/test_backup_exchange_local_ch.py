"""The exchange a native backup's restore makes on `clickhouse local`, against the
production tables (`server/cli/backup.py`, `_take_backup_definitions`): a table the
source kept without the block-number columns is exchanged for the copy of its definition
in the backup, and the copy's name is dropped. The unit fakes record the statements; here
they run, with the materialized view that reads one exchanged table into the other."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.schema import block_columns
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

_PAIR = ", enable_block_number_column = 1, enable_block_offset_column = 1"
_TABLES = ("memory", "memory_versions")


def _copy(table: str) -> str:
    return f"_restore_0123456789ab_{table}"


def _kept_without_the_columns(table: str) -> str:
    """The definition of `loom.<table>` under its copy's name, less the block-number
    columns: a table that held rows when a migration could not set them."""
    ddl = clickhouse_local.ddl(table)
    assert _PAIR in ddl
    named = ddl.replace(f"CREATE TABLE loom.{table}\n", f"CREATE TABLE loom.{_copy(table)}\n")
    return named.replace(_PAIR, "")


def _lacking(tables: list[str], path: Path) -> list[str]:
    rows = clickhouse_local.run(
        ["USE loom"], block_columns.LACKING_SQL, {"db": "loom", "tables": tables}, path=path
    )
    return [str(r["name"]) for r in rows]


def test_tables_exchanged_for_their_copies_keep_the_view_between_them(tmp_path: Path) -> None:
    """Fails when the exchange leaves `memory_versions_mv`, which reads `loom.memory` into
    `loom.memory_versions` by name, on the tables it moved away, so a restored deployment
    records no version of a write, or when the drop of a copy's name leaves a table
    behind."""
    copies = [_copy(t) for t in _TABLES]
    setup = [
        "USE loom",
        *(clickhouse_local.ddl(t) for t in _TABLES),
        clickhouse_local.view("memory_versions_mv"),
        *(_kept_without_the_columns(t) for t in _TABLES),
    ]
    clickhouse_local.run(setup, "SELECT 1", path=tmp_path)
    assert _lacking([*_TABLES, *copies], tmp_path) == copies

    clickhouse_local.run(
        [
            "USE loom",
            *(f"EXCHANGE TABLES loom.{t} AND loom.{_copy(t)}" for t in _TABLES),
            *(f"DROP TABLE IF EXISTS loom.{copy} SYNC" for copy in copies),
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "value, version) VALUES ('acme', 'team', 'bot', 'u-1', '-', 'k', 'v', 1)",
        ],
        "SELECT 1",
        path=tmp_path,
    )

    assert _lacking([*_TABLES, *copies], tmp_path) == list(_TABLES)
    versions = clickhouse_local.run(
        ["USE loom"], "SELECT memory_key, value, version FROM loom.memory_versions", path=tmp_path
    )
    assert versions == [{"memory_key": "k", "value": "v", "version": 1}]
    names = clickhouse_local.run(
        ["USE loom"],
        "SELECT name FROM system.tables WHERE database = 'loom' ORDER BY name",
        path=tmp_path,
    )
    assert [r["name"] for r in names] == ["memory", "memory_versions", "memory_versions_mv"]

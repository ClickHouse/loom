"""The fault gate's census of mechanisms (scripts/gates/testsupport/fault_gate/census.py):
it holds against this tree, and in a temporary copy a planted UNLOGGED table, delivery table
or erasure scope type fails for want of a row, as do a row with no case, a row whose code or
test anchor is gone, a row naming a profile the gate does not run and a row claiming a case
its profile's timeline does not run. The rows name the weaker guarantee ClickHouse-only
documents, which its profile checks in its place."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.gates.testsupport.fault_gate import census, schedule

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """The parts of the tree the census reads, copied."""
    paths = {a.partition("::")[0] for m in census.MECHANISMS for a in (*m.code, *m.tests)}
    paths |= {"server/erasure/api/erasure.py"}
    for path in paths:
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    migrations = tmp_path / "schemas" / "pg_migrations"
    shutil.copytree(ROOT / "schemas" / "pg_migrations", migrations, dirs_exist_ok=True)
    return tmp_path


def test_the_census_holds_against_this_tree() -> None:
    assert census.check(ROOT) == []


def test_the_copied_tree_passes(tree: Path) -> None:
    assert census.check(tree) == []


def test_a_planted_unlogged_table_fails_for_want_of_a_row(tree: Path) -> None:
    (tree / "schemas/pg_migrations/999_planted.sql").write_text(
        "CREATE UNLOGGED TABLE IF NOT EXISTS loom.planted_stage (id bigint);\n"
    )
    assert census.check(tree) == ["UNLOGGED table loom.planted_stage has no row"]


def test_a_planted_delivery_table_fails_for_want_of_a_row(tree: Path) -> None:
    (tree / "schemas/pg_migrations/999_planted.sql").write_text(
        "CREATE TABLE IF NOT EXISTS loom.planted_deliveries (id bigint);\n"
    )
    assert census.check(tree) == ["delivery table loom.planted_deliveries has no row"]


def test_a_planted_scope_type_fails_for_want_of_a_row(tree: Path) -> None:
    path = tree / "server/erasure/api/erasure.py"
    text = path.read_text()
    planted = text.replace('"speaker"]', '"speaker", "planted"]', 1)
    assert planted != text
    path.write_text(planted)
    assert census.check(tree) == ["erasure scope type planted has no row"]


def test_a_row_with_no_case_fails(tree: Path) -> None:
    rows = (replace(census.MECHANISMS[0], cases={}), *census.MECHANISMS[1:])
    assert census.check(tree, rows) == ["memory journal: no case of the gate covers it"]


def test_a_row_whose_code_or_test_anchor_is_gone_fails(tree: Path) -> None:
    (tree / "server/core/unconfirmed.py").write_text("# moved\n")
    (tree / "tests/integration/test_pg_lanes.py").unlink()
    problems = census.check(tree)
    assert "confirmed publication: anchor server/core/unconfirmed.py::marker no longer exists" in (
        problems
    )
    assert any("tests/integration/test_pg_lanes.py no longer exists" in p for p in problems)


def test_the_confirmed_publication_row_is_present() -> None:
    (row,) = [m for m in census.MECHANISMS if m.name == "confirmed publication"]
    assert {"F2", "F3", "F8a", "I2"} <= set(row.cases["postgres"])
    assert "loom.memory_unconfirmed" in row.tables


def test_a_row_naming_an_unknown_profile_fails(tree: Path) -> None:
    first = census.MECHANISMS[0]
    rows = (replace(first, cases={**first.cases, "planted": ("F5",)}), *census.MECHANISMS[1:])
    assert census.check(tree, rows) == ["memory journal: unknown profile planted"]


def test_a_row_claiming_a_case_its_profile_does_not_run_fails(tree: Path) -> None:
    """Lite runs no insert outage, and ClickHouse-only no Postgres failover."""
    by_name = {m.name: m for m in census.MECHANISMS}
    fence = replace(by_name["write fence"], cases={"lite": ("F2", "F5")})
    leases = replace(
        by_name["fenced leases and the election fence"], cases={"clickhouse": ("F1a",)}
    )
    rows = tuple({fence.name: fence, leases.name: leases}.get(m.name, m) for m in census.MECHANISMS)
    assert census.check(tree, rows) == [
        "fenced leases and the election fence: clickhouse does not run F1a",
        "write fence: lite does not run F2",
    ]


def test_every_profile_covers_rows_and_the_clickhouse_only_bound_is_named() -> None:
    for profile in schedule.PROFILES:
        assert [m for m in census.MECHANISMS if profile in m.cases], profile
    by_name = {m.name: m for m in census.MECHANISMS}
    leases = by_name["fenced leases and the election fence"]
    assert "clickhouse" in leases.cases and "fencing token" in leases.bound
    assert [m.name for m in census.MECHANISMS if m.bound] == [leases.name]
    assert list(by_name["memory journal"].cases) == ["postgres"]
    assert by_name["Lite engine directory"].cases == {"lite": ("F5", "I1")}
    assert by_name["write fence"].cases["lite"] == ("F5", "I1")
    replica = by_name["one replica per deployment"]
    assert replica.cases == {"clickhouse": ("F8a", "F8b", "I1", "R")}

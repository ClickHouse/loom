"""The SQL surface's two source views: every sql_v1 view reads its scope and its restricted
namespaces through them, each once per query, and only `server.insights.app.sql_surface_pg`
changes them once the migration made them, since under the Postgres authority a boot points
them at Postgres (docs/reference/sql-surface.md)."""

from __future__ import annotations

import re

import pytest

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.core.schema.journal import migration_number, sorted_migrations
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg

_MADE_IN = 261
_SOURCES = (surface_pg.SCOPE, surface_pg.RESTRICTED, *surface_pg.TABLES)
_VIEW = re.compile(r"CREATE (?:OR REPLACE VIEW|VIEW IF NOT EXISTS) loom\.(\w+)(.*?);", re.S)


def _migrations() -> list[tuple[int, str]]:
    return [
        (migration_number(p.name) or 0, p.read_text(encoding="utf-8"))
        for p in sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
    ]


def _last_views() -> dict[str, tuple[int, str]]:
    """Each view as the last migration that defines it leaves it, with that file's number."""
    views: dict[str, tuple[int, str]] = {}
    for number, text in _migrations():
        for name, body in _VIEW.findall(text):
            views[name] = (number, " ".join(body.split()))
    return views


def test_no_migration_after_the_one_that_makes_them_touches_the_sources() -> None:
    """A later file replacing a source view would undo the boot's pointing of it at
    Postgres, and reopen the surface to the frozen ClickHouse grants."""
    for number, text in _migrations():
        if number <= _MADE_IN:
            continue
        for name in _SOURCES:
            assert not re.search(rf"\b{name}\b", text), (number, name)


def test_the_migration_makes_the_sources_only_when_absent() -> None:
    text = dict(_migrations())[_MADE_IN]
    for name in (surface_pg.SCOPE, surface_pg.RESTRICTED):
        assert f"CREATE VIEW IF NOT EXISTS loom.{name}\n" in text, name
        assert f"OR REPLACE VIEW loom.{name}\n" not in text, name


@pytest.mark.parametrize("view", surface.VIEWS)
def test_each_view_reads_each_source_once_as_a_scalar(view: str) -> None:
    number, body = _last_views()[view]
    assert number >= _MADE_IN, view
    sources = ((surface_pg.SCOPE, "scope_rows"), (surface_pg.RESTRICTED, "restricted_rows"))
    for source, rows in sources:
        scalar = f"(SELECT groupUniqArray((org, namespace)) FROM loom.{source}) AS {rows}"
        assert body.count(f"loom.{source}") == 1 and scalar in body, (view, source)
    for table in ("loom.sql_access", "loom.namespaces", "loom.code_repos"):
        assert table not in body, (view, table)


def test_the_clickhouse_sources_admit_what_the_views_admitted() -> None:
    """Under ClickHouse-only the sources read the tables the views' own CTEs read before."""
    views = _last_views()
    scope = views[surface_pg.SCOPE][1]
    restricted = views[surface_pg.RESTRICTED][1]
    assert scope.endswith(
        "SELECT user_name, org, namespace FROM loom.sql_access FINAL "
        "WHERE granted AND user_name = (SELECT currentUser())"
    )
    assert restricted.endswith(
        "SELECT org, namespace FROM loom.namespaces FINAL WHERE classification = 'restricted' "
        "UNION ALL SELECT org, namespace FROM loom.code_repos FINAL "
        "WHERE classification = 'restricted'"
    )


def test_the_postgres_sources_keep_the_code_registry_leg_and_filter_on_the_caller() -> None:
    restricted = surface_pg.restricted_sql("loom")
    assert "FROM loom.code_repos FINAL WHERE classification = 'restricted'" in restricted
    for sql, table in (
        (restricted, surface_pg.RESTRICTED_TABLE),
        (surface_pg.scope_sql("loom"), surface_pg.SCOPE_TABLE),
    ):
        assert f"FROM loom.{table} WHERE user_name = (SELECT currentUser())" in sql
        assert "DEFINER = CURRENT_USER SQL SECURITY DEFINER" in sql
    closed = surface_pg.closed_sql("loom")
    assert closed.endswith(f"AS {surface_pg.CLOSED_SCOPE}") and "WHERE 0" in closed


def test_each_postgres_view_has_the_columns_its_table_declares() -> None:
    text = (PG_MIGRATIONS_DIR / "076_sql_access.sql").read_text(encoding="utf-8")
    bodies = dict(re.findall(r"CREATE OR REPLACE VIEW loom\.(\w+)[^\n]*\n(.*?);", text, re.S))
    for view, columns in surface_pg.TABLES.values():
        selected = re.split(r"\sFROM\s", bodies[view].removeprefix("SELECT "), maxsplit=1)[0]
        # Each item's alias or column; a comma inside a call's parentheses splits nothing.
        items = re.split(r",(?![^(]*\))", selected)
        assert tuple(re.split(r"\s+AS\s+|\.", i.strip())[-1] for i in items) == columns, view

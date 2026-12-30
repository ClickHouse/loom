"""The SQL surface's memory views serve a row whose value they withhold as `high` without
its people tags (`decision:owner:<key>`, `decision:maker:<key>`), as every read that serves
a `high` decision without its value does: `sql_v1_memories` by the row's own label, and
`sql_v1_memory_history` by the label of any version of the key, which is the test it
withholds a version's value by. Each view reads `tags` through the expression the counts
by tag read (`decision_schema.TAGS_WITHOUT_VALUE_SQL`) and is otherwise the view the
migration before left, column for column. The rows are read on clickhouse-local through
the views as the migration states them."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.domain.decision_schema import TAGS_WITHOUT_VALUE_SQL
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    SURFACE_SOURCES,
    VIEWER,
    ddl,
    migration,
    schema_view,
    view,
)

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

MEMORIES, HISTORY = "sql_v1_memories", "sql_v1_memory_history"
NOW = "535_sql_views_high_row_tags.sql"
# The migration that last stated each view.
BEFORE = {
    MEMORIES: "474_sql_views_leave_out_org_layer.sql",
    HISTORY: "486_sql_history_shadowed_keys.sql",
}
# The test each view withholds a value by, beside a redaction.
WITHHELD = {MEMORIES: "sensitivity = 'high'", HISTORY: "ever_high"}
_TAGS_AS_STORED = " pinned, tags, sensitivity,"

OWNER, MAKER = "decision:owner:ka", "Decision:Maker:kb"
TAGS = ["decision", "deploy", OWNER, MAKER]
OTHER_TAGS = ["decision", "deploy"]


def _migration_view(file: str, name: str) -> str:
    """The statement of the view `name` in the migration `file`."""
    (stmt,) = [s for s in migration(file) if f"VIEW loom.{name}\n" in s]
    return stmt


def _statement(file: str, name: str) -> str:
    """`_migration_view` on one line."""
    return " ".join(_migration_view(file, name).split())


def _served(name: str) -> str:
    """`tags` as the view `name` selects them."""
    return TAGS_WITHOUT_VALUE_SQL.replace("sensitivity = 'high'", WITHHELD[name])


def test_the_migration_replaces_the_two_views_alone() -> None:
    statements = migration(NOW)
    assert len(statements) == 2
    assert all(s.startswith("CREATE OR REPLACE VIEW loom.") for s in statements)


@pytest.mark.parametrize("name", [MEMORIES, HISTORY])
def test_a_view_differs_from_the_one_before_in_its_tags_alone(name: str) -> None:
    """Fails when the view's `tags` are read by another expression than the one the counts
    by tag read, under another test than the one the view withholds a value by, or when
    anything else of the view moved."""
    before = _statement(BEFORE[name], name)
    assert before.count(_TAGS_AS_STORED) == 1 and WITHHELD[name] in before
    assert _statement(NOW, name) == before.replace(
        _TAGS_AS_STORED, f" pinned, {_served(name)} AS tags, sensitivity,"
    )


# What the views read: the memory tables with the view that fills the history, and the
# SQL surface's sources with the tables they read.
TABLES = [
    *(ddl(t) for t in ("memory", "memory_versions", "sql_access", "namespaces", "code_repos")),
    view("memory_versions_mv"),
    *(schema_view(v) for v in SURFACE_SOURCES),
    VIEWER,
]


def _version(key: str, version: int, sensitivity: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, status, tags, sensitivity) VALUES ('o', 'eng', 'a',"
        f" '-', '-', '{key}', 'decision', '{key} v{version}', {version}, 'active', {TAGS!r},"
        f" '{sensitivity}')"
    )


# Four decisions of one owner and one decision maker: one never `high`, one `high`, one
# labelled `high` in its second version and one whose `high` version was followed by a
# version of another label.
ROWS = [
    _version("plain", 1, ""),
    _version("secret", 1, "high"),
    _version("sealed", 1, ""),
    _version("sealed", 2, "high"),
    _version("opened", 1, "high"),
    _version("opened", 2, "medium"),
]


def _read(name: str, statement: str) -> list[tuple[Any, ...]]:
    """(key, version, tags, whether the value is served) of each row the view `name`,
    stated as `statement`, shows a user granted the namespace."""
    rows = clickhouse_local.run(
        [
            *TABLES,
            statement,
            "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
            "SELECT user_name, 'o', 'eng', true FROM loom.viewer",
            *ROWS,
        ],
        "SELECT memory_key, version, tags, value IS NOT NULL AS served"
        f" FROM loom.{name} ORDER BY memory_key, version",
    )
    return [(r["memory_key"], r["version"], r["tags"], bool(r["served"])) for r in rows]


@needs_clickhouse
def test_the_memories_view_serves_a_high_row_without_its_people_tags() -> None:
    """Fails when the view serves a people tag of a row it serves without its value, drops
    another of its tags, or strips a tag of a row whose value it serves."""
    assert _read(MEMORIES, _migration_view(NOW, MEMORIES)) == [
        ("opened", 2, TAGS, True),
        ("plain", 1, TAGS, True),
        ("sealed", 2, OTHER_TAGS, False),
        ("secret", 1, OTHER_TAGS, False),
    ]


@needs_clickhouse
def test_the_history_view_serves_no_people_tag_of_a_key_with_a_high_version() -> None:
    """The view withholds the value of every version of a key that is `high` in any
    version. Fails when it serves a people tag of such a version, of another label too,
    drops another of its tags, or strips a tag of a key that was never `high`."""
    assert _read(HISTORY, _migration_view(NOW, HISTORY)) == [
        ("opened", 1, OTHER_TAGS, False),
        ("opened", 2, OTHER_TAGS, False),
        ("plain", 1, TAGS, True),
        ("sealed", 1, OTHER_TAGS, False),
        ("sealed", 2, OTHER_TAGS, False),
        ("secret", 1, OTHER_TAGS, False),
    ]


@needs_clickhouse
@pytest.mark.parametrize("name", [MEMORIES, HISTORY])
def test_the_view_before_serves_the_tags_as_stored(name: str) -> None:
    """The view as the migration before left it, on the same rows, serves every row's
    tags whole: without the change the two cases above fail."""
    rows = _read(name, _migration_view(BEFORE[name], name))
    assert rows and all(tags == TAGS for _, _, tags, _ in rows)
    assert not all(served for _, _, _, served in rows)


@needs_clickhouse
@pytest.mark.parametrize("name", [MEMORIES, HISTORY])
def test_the_columns_are_those_of_the_view_before(name: str) -> None:
    """Fails when a column of the view changed its name, its place or its type: a query
    written against the view before reads the same columns."""
    before = _migration_view(BEFORE[name], name).replace(f"loom.{name}", "loom.before", 1)
    rows = clickhouse_local.run(
        [*TABLES, _migration_view(NOW, name), before],
        "SELECT table, groupArray((name, type)) AS columns FROM "
        "(SELECT table, name, type FROM system.columns WHERE database = 'loom' "
        f"AND table IN ('{name}', 'before') ORDER BY table, position) GROUP BY table",
    )
    columns = {r["table"]: r["columns"] for r in rows}
    assert columns["before"] and columns[name] == columns["before"]

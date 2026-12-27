"""The SQL surface's memory history leaves out every version of a key whose newest version
in its namespace is a deletion while the namespace's derived shadow holds the key live: a
keyed write stored in the shadow tombstones the namespace's head, and its earlier versions
would read as the key's history to a user no view lets read the current one. A key whose
namespace head is live, or that the shadow does not hold under the same org, agent, user
and session, reads as before, as does one held live in another namespace's shadow, and the
view's columns do not change. The rule runs on clickhouse-local, as the migration states it
and as the schema dump holds it, under a grant of the namespace, of its org and of the
deployment."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple

import pytest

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

HISTORY = "sql_v1_memory_history"
SHADOW = "eng~derived"


def _migration_view(file: str) -> str:
    """The history view's statement in the migration `file`."""
    (stmt,) = [s for s in migration(file) if f"VIEW loom.{HISTORY}\n" in s]
    return stmt


KEY_RULE = _migration_view("486_sql_history_shadowed_keys.sql")
# What the view reads: the memory tables with the view that fills the history, and the
# SQL surface's sources with the tables they read.
TABLES = [
    *(ddl(t) for t in ("memory", "memory_versions", "sql_access", "namespaces", "code_repos")),
    view("memory_versions_mv"),
    *(schema_view(v) for v in SURFACE_SOURCES),
    VIEWER,
]


class Version(NamedTuple):
    """A version of `key`, live or a deletion."""

    namespace: str
    key: str
    version: int
    deleted: bool = False
    agent: str = "a"
    user_id: str = "-"
    session_id: str = "-"
    org: str = "o"


def _insert(rows: Sequence[Version]) -> str:
    """The `loom.memory` insert of `rows`, which the history view's source records version
    by version."""
    values = ", ".join(
        f"('{r.org}', '{r.namespace}', '{r.agent}', '{r.user_id}', '{r.session_id}', "
        f"'{r.key}', '{r.key} v{r.version}', {r.version}, "
        + ("'2026-01-02 00:00:00', 'tombstoned')" if r.deleted else "NULL, 'active')")
        for r in rows
    )
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"value, version, tombstoned_at, status) VALUES {values}"
    )


# A labelled revision: the current version in the shadow, the namespace's head tombstoned.
MOVED = [Version("eng", "moved", 1), Version(SHADOW, "moved", 2), Version("eng", "moved", 3, True)]
# Keys whose head in `eng` is live: a row kept for x beside the shared row, whichever user
# the shared row has, and a key written again in `eng` after it moved.
LIVE = [Version("eng", "kept", 1), Version(SHADOW, "kept", 2, user_id="x")]
LIVE += [Version("eng", "own", 1, user_id="x"), Version(SHADOW, "own", 2, user_id="x")]
LIVE += [Version("eng", "again", 1), Version("eng", "again", 2, True)]
LIVE += [Version(SHADOW, "again", 3), Version("eng", "again", 4)]
# Keys whose head in `eng` is a deletion while a shadow holds the key live under another
# agent, user, session, namespace or org: the shared row deleted outright beside a row kept
# for x, and the like. Each shows every version, the deletion included.
DELETED = [Version("eng", "moved", 1, agent="b"), Version("eng", "moved", 2, True, agent="b")]
DELETED += [Version("eng", "shared", 1), Version(SHADOW, "shared", 2, user_id="x")]
DELETED += [Version("eng", "shared", 3, True)]
DELETED += [Version("eng", "chat", 1, session_id="s1"), Version(SHADOW, "chat", 2, session_id="s2")]
DELETED += [Version("eng", "chat", 3, True, session_id="s1")]
DELETED += [Version("eng", "elsewhere", 1), Version("ops~derived", "elsewhere", 2)]
DELETED += [Version("eng", "elsewhere", 3, True)]
DELETED += [Version("eng", "other-org", 1), Version(SHADOW, "other-org", 2, org="p")]
DELETED += [Version("eng", "other-org", 3, True)]
# A key deleted with nothing in a shadow, and a plain key.
DELETED += [Version("eng", "gone", 1), Version("eng", "gone", 2, True), Version("eng", "plain", 1)]
# `eng`'s versions the view shows: (agent, user_id, session_id, key, version).
SHOWN = [
    ("a", "-", "-", "again", 1),
    ("a", "-", "-", "again", 2),
    ("a", "-", "-", "again", 4),
    ("a", "-", "s1", "chat", 1),
    ("a", "-", "s1", "chat", 3),
    ("a", "-", "-", "elsewhere", 1),
    ("a", "-", "-", "elsewhere", 3),
    ("a", "-", "-", "gone", 1),
    ("a", "-", "-", "gone", 2),
    ("a", "-", "-", "kept", 1),
    ("b", "-", "-", "moved", 1),
    ("b", "-", "-", "moved", 2),
    ("a", "-", "-", "other-org", 1),
    ("a", "-", "-", "other-org", 3),
    ("a", "x", "-", "own", 1),
    ("a", "-", "-", "plain", 1),
    ("a", "-", "-", "shared", 1),
    ("a", "-", "-", "shared", 3),
]


def _history(statement: str, grant: tuple[str, str]) -> list[tuple[Any, ...]]:
    """`eng`'s rows of the history view `statement` in org `o` for a user granted
    `grant`."""
    org, namespace = grant
    rows = clickhouse_local.run(
        [
            *TABLES,
            statement,
            "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
            f"SELECT user_name, '{org}', '{namespace}', true FROM loom.viewer",
            _insert([*MOVED, *LIVE, *DELETED]),
        ],
        f"SELECT agent, user_id, session_id, memory_key, version FROM loom.{HISTORY} "
        "WHERE org = 'o' AND namespace = 'eng' "
        "ORDER BY memory_key, agent, user_id, session_id, version",
    )
    return [tuple(r.values()) for r in rows]


@needs_clickhouse
@pytest.mark.parametrize("grant", [("o", "eng"), ("o", "*"), ("*", "*")])
@pytest.mark.parametrize("source", ["migration", "schema"])
def test_a_key_whose_head_is_in_the_shadow_shows_no_version(
    grant: tuple[str, str], source: str
) -> None:
    """Under the org's and the deployment's grants, the shadows of `ops` and of org `p`
    are read too, and hide none of `eng`'s versions."""
    statement = KEY_RULE if source == "migration" else schema_view(HISTORY)
    assert _history(statement, grant) == SHOWN


@needs_clickhouse
def test_the_view_before_shows_the_moved_keys_versions() -> None:
    """The view as migration 474 left it, on the same rows, shows the moved key's versions:
    without the rule the case above fails."""
    before = _migration_view("474_sql_views_leave_out_org_layer.sql")
    moved = [("a", "-", "-", "moved", 1), ("a", "-", "-", "moved", 3)]
    in_order = sorted([*SHOWN, *moved], key=lambda r: (r[3], r[0], r[1], r[2], r[4]))
    assert _history(before, ("o", "eng")) == in_order


@needs_clickhouse
def test_the_columns_are_those_of_the_view_before() -> None:
    before = _migration_view("474_sql_views_leave_out_org_layer.sql")
    rows = clickhouse_local.run(
        [*TABLES, KEY_RULE, before.replace(f"loom.{HISTORY}", "loom.before", 1)],
        "SELECT table, groupArray((name, type)) AS columns FROM "
        "(SELECT table, name, type FROM system.columns WHERE database = 'loom' "
        f"AND table IN ('{HISTORY}', 'before') ORDER BY table, position) GROUP BY table",
    )
    columns = {r["table"]: r["columns"] for r in rows}
    assert columns["before"] and columns[HISTORY] == columns["before"]

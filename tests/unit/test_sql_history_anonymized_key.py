"""`loom.sql_v1_memory_history` withholds `value` and `content_sha256` of every version of a
key at or below the newest version an `anonymize` expiry wrote, as `memory.history` does,
and answers `value_withheld` `'redacted'` for each. The expiry writes one version, whose
`redaction_reason` starts with `expire_reasons.ANONYMIZED_REASON`, and the view reads the
key's newest such version beside its other two aggregates over a key. A version written
above it is served as any other, and a key no expiry anonymized reads by its versions' own
columns. The view is otherwise the one the migration before left, column for column. The
rows are read on clickhouse-local through the view as the migration states it and, for a
key written again, as the schema dump holds it."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import pytest

from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.domain.redaction_lineage import REDACTED_VALUE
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
NOW = "560_sql_history_anonymized_keys.sql"
# The migration that last stated the view.
BEFORE = "549_sql_views_high_row_tags.sql"

# The places of the statement the marker joins: the test a value and its hash are served
# by, the test of `'redacted'`, and the last aggregate over a key with the window the
# aggregates share.
_SERVED = "redacted_at IS NULL AND NOT ever_high,"
_REDACTED = "redacted_at IS NOT NULL,"
_OVER_A_KEY = "OVER ( PARTITION BY org, namespace, agent, user_id, session_id, memory_key)"
_LAST_AGGREGATE = f"{_OVER_A_KEY} AS head_deleted"


def _migration_view(file: str) -> str:
    """The history view's statement in the migration `file`."""
    (stmt,) = [s for s in migration(file) if f"VIEW loom.{HISTORY}\n" in s]
    return stmt


def _statement(file: str) -> str:
    """`_migration_view` on one line."""
    return " ".join(_migration_view(file).split())


def test_the_migration_replaces_the_history_view_alone() -> None:
    (statement,) = migration(NOW)
    assert statement.startswith(f"CREATE OR REPLACE VIEW loom.{HISTORY}\n")


def test_the_view_differs_from_the_one_before_in_the_marker_alone() -> None:
    """Fails when the view reads the key's newest anonymized version by another aggregate
    or over another window than its other aggregates, serves a value or its hash, or
    answers `'redacted'`, under another test of it, or when anything else of the view
    moved."""
    before = _statement(BEFORE)
    assert before.count(_SERVED) == 2
    assert before.count(_REDACTED) == 1 and before.count(_LAST_AGGREGATE) == 1
    marker = f"maxIf(version, startsWith(redaction_reason, '{ANONYMIZED_REASON}'))"
    aggregates = f"{_LAST_AGGREGATE}, {marker} {_OVER_A_KEY} AS anonymized_through"
    assert _statement(NOW) == (
        before.replace(_SERVED, _SERVED[:-1] + " AND version > anonymized_through,")
        .replace(_REDACTED, _REDACTED[:-1] + " OR version <= anonymized_through,")
        .replace(_LAST_AGGREGATE, aggregates)
    )


def test_the_view_tests_the_reason_the_expiry_stamps() -> None:
    """Fails when the prefix the view tests a version's `redaction_reason` by is not the
    one the expiry stamps on the version it writes and `memory.history` reads the key's
    marker by."""
    tested = re.findall(r"startsWith\(redaction_reason, '([^']*)'\)", _migration_view(NOW))
    assert tested == [ANONYMIZED_REASON]


# What the view reads: the memory tables with the view that fills the history, and the
# SQL surface's sources with the tables they read.
TABLES = [
    *(ddl(t) for t in ("memory", "memory_versions", "sql_access", "namespaces", "code_repos")),
    view("memory_versions_mv"),
    *(schema_view(v) for v in SURFACE_SOURCES),
    VIEWER,
]
GRANT = (
    "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
    "SELECT user_name, 'o', 'eng', true FROM loom.viewer"
)
REDACTED_AT = "2024-05-01 00:00:00"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _insert(key: str, version: int, value: str, sha: str, **columns: str) -> str:
    """A version of `key` in `o/eng` with `value` and its hash, under agent `a` unless
    `columns` name another."""
    row = {
        "org": "o",
        "namespace": "eng",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "fact",
        "value": value,
        "content_sha256": sha,
        "status": "active",
        **columns,
    }
    values = ", ".join(f"'{v}'" for v in row.values())
    return f"INSERT INTO loom.memory ({', '.join(row)}, version) VALUES ({values}, {version})"


def _text(key: str, version: int, **columns: str) -> str:
    """A version of `key` that holds text."""
    value = f"{key} v{version}"
    return _insert(key, version, value, _sha(value), **columns)


def _shell(key: str, version: int, reason: str = ANONYMIZED_REASON, **columns: str) -> str:
    """The version an `anonymize` expiry writes over `key`: the marker value, its hash, a
    redaction time and the expiry's reason, alone or before the write's `expire_reason`."""
    stamped = {"redacted_at": REDACTED_AT, "redaction_reason": reason, **columns}
    return _insert(key, version, json.dumps(ANONYMIZED_VALUE), ANONYMIZED_SHA, **stamped)


def _redaction(key: str, version: int) -> str:
    """A version of `key` a redaction of its own scrubbed, under the redaction's reason."""
    stamped = {"redacted_at": REDACTED_AT, "redaction_reason": "pii"}
    return _insert(key, version, REDACTED_VALUE, _sha(REDACTED_VALUE), **stamped)


HIGH = {"sensitivity": "high"}
# `plain`: no expiry. `expired`: its newest version is the expiry's; another agent's key of
# the name holds no such version. `lapsed`: two expiries, the newer with a reason after the
# marker. `rewritten`: written again after the expiry. `secret`: labelled `high`, with an
# expiry between its versions. `scrubbed`: its newest version is a redaction of its own.
# `rejected`: the expiry ran over a rejected head, so its version is rejected too.
ROWS = [
    _text("plain", 1),
    _text("plain", 2),
    _text("expired", 1),
    _text("expired", 2),
    _shell("expired", 3),
    _text("expired", 1, agent="b"),
    _text("lapsed", 1),
    _shell("lapsed", 2),
    _text("lapsed", 3),
    _shell("lapsed", 4, f"{ANONYMIZED_REASON}|retention"),
    _text("rewritten", 1),
    _shell("rewritten", 2),
    _text("rewritten", 3),
    _text("rewritten", 4),
    _text("secret", 1, **HIGH),
    _shell("secret", 2, **HIGH),
    _text("secret", 3, **HIGH),
    _text("scrubbed", 1),
    _redaction("scrubbed", 2),
    _text("rejected", 1),
    _text("rejected", 2, status="rejected"),
    _shell("rejected", 3, status="rejected"),
]

Row = tuple[str, str, int, str | None, str, str | None]


def _served(key: str, version: int, agent: str = "a") -> Row:
    """A version whose text and hash the view serves."""
    value = f"{key} v{version}"
    return (agent, key, version, value, "", _sha(value))


def _withheld(key: str, version: int, how: str = "redacted") -> Row:
    """A version the view serves without its value and its hash."""
    return ("a", key, version, None, how, None)


def _read(where: str, source: str = "migration") -> list[tuple[Any, ...]]:
    """(agent, key, version, value, `value_withheld`, hash) of each row matching `where`
    that the view shows a user granted the namespace: the view as the migration states it,
    or as the schema dump holds it."""
    statement = _migration_view(NOW) if source == "migration" else schema_view(HISTORY)
    rows = clickhouse_local.run(
        [*TABLES, statement, GRANT, *ROWS],
        "SELECT agent, memory_key, version, value, value_withheld, content_sha256"
        f" FROM loom.{HISTORY} WHERE {where} ORDER BY memory_key, agent, version",
    )
    return [tuple(r.values()) for r in rows]


@needs_clickhouse
def test_a_key_no_expiry_anonymized_is_served_whole() -> None:
    """Fails when the view withholds a version of a key that holds no version of an
    expiry."""
    assert _read("memory_key = 'plain'") == [_served("plain", 1), _served("plain", 2)]


@needs_clickhouse
def test_every_version_up_to_the_anonymized_one_is_withheld_as_redacted() -> None:
    """Fails when the view serves the value or the hash of a version at or below the one
    the expiry wrote, answers anything but `'redacted'` for it, or withholds another
    agent's key of the same name, which the expiry did not reach."""
    assert _read("memory_key = 'expired'") == [
        _withheld("expired", 1),
        _withheld("expired", 2),
        _withheld("expired", 3),
        _served("expired", 1, agent="b"),
    ]


@needs_clickhouse
def test_the_newest_expiry_decides_with_a_reason_after_its_marker_too() -> None:
    """Fails when the view reads an older expiry's version where a newer one stands, or
    misses one whose reason carries the write's `expire_reason` after the marker."""
    assert _read("memory_key = 'lapsed'") == [_withheld("lapsed", v) for v in (1, 2, 3, 4)]


@needs_clickhouse
@pytest.mark.parametrize("source", ["migration", "schema"])
def test_a_version_written_after_the_expiry_is_served(source: str) -> None:
    """Fails when the view withholds a version above the one the expiry wrote, or serves
    one at or below it once the key is written again. The schema dump holds the view's
    newest statement, so its leg fails when a later migration states the view without the
    key's newest anonymized version."""
    assert _read("memory_key = 'rewritten'", source) == [
        _withheld("rewritten", 1),
        _withheld("rewritten", 2),
        _served("rewritten", 3),
        _served("rewritten", 4),
    ]


@needs_clickhouse
def test_a_high_key_is_redacted_up_to_the_expiry_and_sensitive_above_it() -> None:
    """Fails when a version of a `high` key at or below the expiry's answers `'sensitive'`,
    as the version above it does, or when the view serves any of the key's values."""
    assert _read("memory_key = 'secret'") == [
        _withheld("secret", 1),
        _withheld("secret", 2),
        _withheld("secret", 3, "sensitive"),
    ]


@needs_clickhouse
def test_a_filter_on_one_older_version_still_sees_the_later_expiry() -> None:
    """Fails when the view decides a version by the rows a caller's filter keeps: the
    filter runs on the view's rows, after the key's versions were read."""
    assert _read("memory_key = 'expired' AND agent = 'a' AND version = 1") == [
        _withheld("expired", 1)
    ]


@needs_clickhouse
def test_a_redaction_of_one_version_withholds_that_version_alone() -> None:
    """Fails when a redaction that is no expiry's withholds the versions below it: a
    redaction scrubs the versions it names, and the others are served."""
    assert _read("memory_key = 'scrubbed'") == [_served("scrubbed", 1), _withheld("scrubbed", 2)]


@needs_clickhouse
def test_an_expiry_the_view_lists_no_row_for_withholds_the_versions_below_it() -> None:
    """Fails when the view reads a key's expiry after its own row filter: an expiry over a
    rejected head writes a rejected version, which the view lists no row for, and
    `memory.history` reads its bound over every status."""
    assert _read("memory_key = 'rejected'") == [_withheld("rejected", 1)]


@needs_clickhouse
def test_the_columns_are_those_of_the_view_before() -> None:
    """Fails when a column of the view changed its name, its place or its type, or the
    view gained one: a query written against the view before reads the same columns."""
    before = _migration_view(BEFORE).replace(f"loom.{HISTORY}", "loom.before", 1)
    rows = clickhouse_local.run(
        [*TABLES, _migration_view(NOW), before],
        "SELECT table, groupArray((name, type)) AS columns FROM "
        "(SELECT table, name, type FROM system.columns WHERE database = 'loom' "
        f"AND table IN ('{HISTORY}', 'before') ORDER BY table, position) GROUP BY table",
    )
    columns = {r["table"]: r["columns"] for r in rows}
    assert columns["before"] and columns[HISTORY] == columns["before"]

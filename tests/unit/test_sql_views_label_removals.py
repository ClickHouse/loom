"""No memory view of the SQL surface lists a row that carries a label removal
(`reach_removed`): a view cannot check whether its reader holds the removed namespace, so
it leaves out every such row, as a count kept for every reader does. `loom.sql_v1_memories`
leaves out a head that carries one. `loom.sql_v1_memory_history` leaves out a version that
carries one and every version of a key whose newest version does, and a version it leaves
out still counts for the key's `high` label and its newest `anonymize` expiry. A
conversation turn is stored with no removal, so `loom.sql_v1_conversations` tests none.
The memory views serve a version whose value they withhold without the tags about its
text (`ABOUT_THE_TEXT`: its set-aside note and the two labels a write sets from the
text, each compared in lower case), under the test they serve the value and its hash by.
Each view is otherwise the one the migration before left, column for column.
The rows are read on clickhouse-local through each view as the last migration that replaces
it leaves it, so a later replacement of a view keeps these rules."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from functools import cache
from typing import Any

import pytest

from server.core.label_scope import Removal
from server.core.paths import MIGRATIONS_DIR
from server.core.schema.journal import sorted_migrations, split_statements
from server.knowledge.store import conversations
from server.knowledge.store.conversations import MessageInsert
from server.memory.app import curation
from server.memory.domain.decision_schema import OWNER_TAG, TAGS_WITHOUT_VALUE_SQL
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.domain.record_kinds import SET_ASIDE_NOTE, with_set_aside
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX, SENSITIVITY_TAG_PREFIX
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH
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
NOW = "562_sql_views_leave_out_label_removals.sql"
# The migration that last stated each view.
BEFORE = {
    MEMORIES: "549_sql_views_high_row_tags.sql",
    HISTORY: "560_sql_history_anonymized_keys.sql",
}
# The test each memory view serves a value and its hash by, and the part of it that holds
# for a `high` row, by which the view before read `tags`.
SERVED = {
    MEMORIES: "redacted_at IS NULL AND sensitivity != 'high'",
    HISTORY: "redacted_at IS NULL AND NOT ever_high AND version > anonymized_through",
}
HIGH_TEST = {MEMORIES: "sensitivity = 'high'", HISTORY: "ever_high"}
# The prefixes of the tags about a row's text, which a memory view serves only with the
# row's value: its set-aside note, and the two labels a write sets from the text. The
# tuple is the one `memory.history` drops them by from a version it lists without its text.
ABOUT_THE_TEXT = curation._ABOUT_THE_TEXT
# The places of the history's statement the removal terms join: the end of its row filter
# before its test of a deleted head, and the last aggregate over a key with the window the
# aggregates share.
_ROW_FILTER = "WHERE status != 'rejected' AND NOT (head_deleted"
_OVER_A_KEY = "OVER ( PARTITION BY org, namespace, agent, user_id, session_id, memory_key)"
_LAST_AGGREGATE = f"{_OVER_A_KEY} AS anonymized_through"
# The test of a tag that holds one of the prefixes that follow it, in lower case.
_HOLDS = "multiSearchAny(lowerUTF8(t), "


def _migration_view(file: str, name: str) -> str:
    """The statement of the view `name` in the migration `file`."""
    (stmt,) = [s for s in migration(file) if f"VIEW loom.{name}\n" in s]
    return stmt


def _statement(file: str, name: str) -> str:
    """`_migration_view` on one line."""
    return " ".join(_migration_view(file, name).split())


@cache
def _stated(name: str) -> str:
    """The statement of the view `name` in the last migration that replaces it."""
    replaces = f"CREATE OR REPLACE VIEW loom.{name}\n"
    statements = [
        s
        for path in sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
        for s in split_statements(path.read_text(encoding="utf-8"))
        if s.startswith(replaces)
    ]
    return statements[-1]


def _tags_before(name: str) -> str:
    """`tags` as the view `name` selected them before: a `high` row's without its people
    tags."""
    return TAGS_WITHOUT_VALUE_SQL.replace("sensitivity = 'high'", HIGH_TEST[name])


def _tags_now(name: str) -> str:
    """`tags` as the view `name` selects them: whole where it serves the value, and
    elsewhere what it selected before, less the tags that hold a prefix of the tags about
    the row's text, in lower case."""
    about = ", ".join(f"'{prefix}'" for prefix in ABOUT_THE_TEXT)
    dropped = f"arrayFilter(t -> NOT {_HOLDS}[{about}]), {_tags_before(name)})"
    return f"if({SERVED[name]}, tags, {dropped})"


def test_the_migration_replaces_the_two_memory_views_alone() -> None:
    statements = migration(NOW)
    assert [s.split("\n", 1)[0] for s in statements] == [
        f"CREATE OR REPLACE VIEW loom.{name}" for name in (MEMORIES, HISTORY)
    ]


async def test_a_turn_is_stored_with_no_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the row a turn's insert sends holds a removal, for a turn of a namespace
    or for one drawn from per-item reads into a derived shadow: `sql_v1_conversations`
    tests none, so it would list a turn row a Loom read hides from a reader who does not
    hold the removed namespace."""

    async def no_erasure(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(conversations.erasure_hold, "hold", no_erasure)
    ch = RecordingCH()
    turn = {"org": "o", "agent": "a", "thread_id": "t", "role": "user", "content": "hello"}
    drawn = {"input_namespaces": ("eng", "source"), "label_set_id": 7}
    await conversations.append(MessageInsert(namespace="eng", msg_id="m1", **turn), ch=ch)  # type: ignore[arg-type]
    await conversations.append(
        MessageInsert(namespace="eng~derived", msg_id="m2", **turn, **drawn),
        ch=ch,  # type: ignore[arg-type]
    )
    plain, labelled = ch.inserted("loom.conversations")
    assert (plain["namespace"], labelled["label_set_id"]) == ("eng", 7)
    assert "reach_removed" not in plain | labelled
    assert "reach_removed" not in MessageInsert.model_fields


def test_the_memories_view_differs_from_the_one_before_in_the_removal_and_the_tags() -> None:
    """Fails when the view tests a head's removals by another term, reads `tags` under
    another test than the one it serves a value and its hash by, or when anything else of
    the view moved."""
    before = _statement(BEFORE[MEMORIES], MEMORIES)
    assert before.count(f"{_tags_before(MEMORIES)} AS tags,") == 1
    assert before.count(SERVED[MEMORIES]) == 2
    assert _statement(NOW, MEMORIES) == (
        before.replace(_tags_before(MEMORIES), _tags_now(MEMORIES)) + " AND empty(reach_removed)"
    )


def test_the_history_view_differs_from_the_one_before_in_the_removal_and_the_tags() -> None:
    """Fails when the view reads a key's newest version's removals by another aggregate or
    over another window than its other aggregates, filters a version before the
    aggregates read it, reads `tags` under another test than the one it serves a value and
    its hash by, or when anything else of the view moved."""
    before = _statement(BEFORE[HISTORY], HISTORY)
    assert before.count(f"{_tags_before(HISTORY)} AS tags,") == 1
    assert before.count(SERVED[HISTORY]) == 2
    assert before.count(_ROW_FILTER) == 1 and before.count(_LAST_AGGREGATE) == 1
    head = f"argMax(notEmpty(reach_removed), version) {_OVER_A_KEY} AS head_removed"
    kept = "WHERE status != 'rejected' AND empty(reach_removed) AND NOT head_removed AND NOT ("
    assert _statement(NOW, HISTORY) == (
        before.replace(_tags_before(HISTORY), _tags_now(HISTORY))
        .replace(_LAST_AGGREGATE, f"{_LAST_AGGREGATE}, {head}")
        .replace(_ROW_FILTER, f"{kept}head_deleted")
    )


@pytest.mark.parametrize("name", [MEMORIES, HISTORY])
def test_a_memory_view_tests_the_prefixes_the_tags_about_a_text_are_stored_under(
    name: str,
) -> None:
    """Fails when the prefixes a view drops a tag by are not the ones the tags about a
    row's text are stored under (a set-aside note, which a redaction drops from the version
    it scrubs, and the two labels a write sets from the text), when a prefix holds a
    capital, which a tag in lower case never holds, or when the view tests them under a
    test of its own beside the one it serves the value and its hash by."""
    statement = _statement(NOW, name)
    (about,) = re.findall(re.escape(_HOLDS) + r"\[([^\]]*)\]\)", statement)
    assert re.findall(r"'([^']*)'", about) == list(ABOUT_THE_TEXT)
    assert all(prefix == prefix.lower() for prefix in ABOUT_THE_TEXT)
    assert statement.count("startsWith(lowerUTF8(t), 'decision:") == 2
    assert statement.count(SERVED[name]) == 3


# What the views read: the memory tables with the view that fills the history, and the SQL
# surface's sources with the tables they read.
TABLES = [
    *(ddl(t) for t in ("memory", "memory_versions")),
    *(ddl(t) for t in ("sql_access", "namespaces", "code_repos")),
    view("memory_versions_mv"),
    *(schema_view(v) for v in SURFACE_SOURCES),
    VIEWER,
]
GRANT = (
    "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
    "SELECT user_name, 'o', 'eng', true FROM loom.viewer"
)
# The removal a row of `eng` carries for a namespace its label dropped.
REMOVED = {"reach_removed": [Removal("eng", "source", 1, "everyone").entry]}
HIGH = {"sensitivity": "high"}
REDACTED_AT = "2024-05-01 00:00:00"
# The labels a write sets from a row's text, as its tags hold them.
LABELS = [f"{SENSITIVITY_TAG_PREFIX}medium", f"{ATTRIBUTE_TAG_PREFIX}gender"]
# The tags of a labelled row set aside with a note, the note itself, the tags a redaction
# leaves of them, and the ones a view serves of a row without its value.
ASIDE = with_set_aside(["deploy", *LABELS], "scope", "not this quarter", date(2024, 5, 1))
NOTE = f"{SET_ASIDE_NOTE}not this quarter"
NO_NOTE = [t for t in ASIDE if t != NOTE]
WITHOUT_TEXT = [t for t in ASIDE if not t.startswith(ABOUT_THE_TEXT)]
# The labels as a caller spelled them, in capitals and after a space, beside which a write
# sets none of its own, and a caller's tag that holds a label's prefix past its start.
SPELLED = [LABELS[0].title(), f" {LABELS[1].title()}", "team-attribute:eu"]
OWNER = f"{OWNER_TAG}ka"


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _insert(table: str, row: dict[str, Any]) -> str:
    """An insert of `row` into `loom.<table>`: a text, a number or an array of texts in
    each column."""
    values = ", ".join(repr(v) for v in row.values())
    return f"INSERT INTO loom.{table} ({', '.join(row)}) VALUES ({values})"


def _version(key: str, version: int, **columns: Any) -> str:
    """A version of `key` in `o/eng` that holds the text `<key> v<version>`, under agent
    `a` unless `columns` name another."""
    value = f"{key} v{version}"
    row = {"memory_key": key, "version": version, "value": value, "content_sha256": _sha(value)}
    identity = {"org": "o", "namespace": "eng", "agent": "a", "user_id": "-", "session_id": "-"}
    return _insert("memory", identity | row | {"memory_type": "fact", "status": "active"} | columns)


def _shell(key: str, version: int, **columns: Any) -> str:
    """The version an `anonymize` expiry writes over `key`: the marker value, its hash, a
    redaction time and the expiry's reason."""
    stamped = {"redacted_at": REDACTED_AT, "redaction_reason": ANONYMIZED_REASON}
    marker = {"value": json.dumps(ANONYMIZED_VALUE), "content_sha256": ANONYMIZED_SHA}
    return _version(key, version, **marker, **stamped, **columns)


def _scrubbed(key: str, version: int, **columns: Any) -> str:
    """A version of `key` a redaction scrubbed."""
    stamped = {"redacted_at": REDACTED_AT, "redaction_reason": "pii"}
    scrubbed = {"value": REDACTED_VALUE, "content_sha256": _sha(REDACTED_VALUE)}
    return _version(key, version, **scrubbed, **stamped, **columns)


# `plain`: no removal. `drawn`: its one version carries a removal. `closed`: its newest
# version carries one, and another agent's key of the name carries none. `reopened`: its
# older version carries one and is `high`. `expired`: an expiry's version carries one,
# between two versions that carry none. `aside`: set aside with a note. `aside-secret`:
# the same, `high`, with a people tag. `aside-lapsed`: set aside, anonymized by an expiry,
# then written again with the note. `aside-scrubbed`: a redacted version whose tags hold
# a note. `aside-spelled`: a redacted version whose labels a caller spelled in capitals,
# one of them after a space, beside a tag that holds a label's prefix past its start.
MEMORY_ROWS = [
    _version("plain", 1),
    _version("plain", 2),
    _version("drawn", 1, **REMOVED),
    _version("closed", 1),
    _version("closed", 2, **REMOVED),
    _version("closed", 1, agent="b"),
    _version("reopened", 1, **REMOVED, **HIGH),
    _version("reopened", 2),
    _version("expired", 1),
    _shell("expired", 2, **REMOVED),
    _version("expired", 3),
    _version("aside", 1, tags=ASIDE),
    _version("aside-secret", 1, tags=[*ASIDE, OWNER], **HIGH),
    _version("aside-lapsed", 1, tags=ASIDE),
    _shell("aside-lapsed", 2, tags=NO_NOTE),
    _version("aside-lapsed", 3, tags=ASIDE),
    _scrubbed("aside-scrubbed", 1, tags=ASIDE),
    _scrubbed("aside-spelled", 1, tags=["deploy", *SPELLED]),
]


def _read(statement: str, columns: str, where: str = "1") -> list[tuple[Any, ...]]:
    """`columns` of each row matching `where` that the view `statement` creates shows a
    user granted the namespace, in the columns' order."""
    (name,) = re.findall(r"VIEW loom\.(\w+)\n", statement)
    rows = clickhouse_local.run(
        [*TABLES, statement, GRANT, *MEMORY_ROWS],
        f"SELECT {columns} FROM loom.{name} WHERE {where} ORDER BY {columns}",
    )
    return [tuple(r.values()) for r in rows]


_VERSION = "memory_key, agent, version, value, value_withheld"
_KEYS = "memory_key IN ('plain', 'drawn', 'closed', 'reopened', 'expired')"


@needs_clickhouse
def test_the_memories_view_lists_no_head_that_carries_a_removal() -> None:
    """Fails when the view lists a key whose current version carries a removal, or leaves
    out one whose current version carries none: another agent's key of the name, or a key
    whose older version alone carries one."""
    assert _read(_stated(MEMORIES), _VERSION, _KEYS) == [
        ("closed", "b", 1, "closed v1", ""),
        ("expired", "a", 3, "expired v3", ""),
        ("plain", "a", 2, "plain v2", ""),
        ("reopened", "a", 2, "reopened v2", ""),
    ]


@needs_clickhouse
def test_the_history_lists_no_version_that_carries_a_removal() -> None:
    """Fails when the history lists a version that carries a removal, or leaves out a
    version of a key no version of which carries one."""
    history = _stated(HISTORY)
    assert _read(history, _VERSION, "memory_key = 'drawn'") == []
    assert _read(history, _VERSION, "memory_key = 'plain'") == [
        ("plain", "a", 1, "plain v1", ""),
        ("plain", "a", 2, "plain v2", ""),
    ]


@needs_clickhouse
def test_the_history_lists_no_version_of_a_key_whose_newest_version_carries_a_removal() -> None:
    """Fails when the history lists an older version of such a key, under a filter on that
    version too, or leaves out another agent's key of the name, whose newest version
    carries none."""
    history = _stated(HISTORY)
    assert _read(history, _VERSION, "memory_key = 'closed'") == [
        ("closed", "b", 1, "closed v1", "")
    ]
    assert _read(history, _VERSION, "memory_key = 'closed' AND agent = 'a' AND version = 1") == []


@needs_clickhouse
def test_a_version_the_history_leaves_out_still_labels_its_key_high() -> None:
    """Fails when the history decides a key's `high` label by the versions it lists: the
    older version carries a removal and is `high`, so the version above it is listed
    without its value."""
    assert _read(_stated(HISTORY), _VERSION, "memory_key = 'reopened'") == [
        ("reopened", "a", 2, None, "sensitive")
    ]


@needs_clickhouse
def test_a_version_the_history_leaves_out_still_bounds_its_keys_anonymized_versions() -> None:
    """Fails when the history reads a key's newest `anonymize` expiry from the versions it
    lists: the expiry's version carries a removal, so the version below it is listed
    without its value and the one above it with."""
    assert _read(_stated(HISTORY), _VERSION, "memory_key = 'expired'") == [
        ("expired", "a", 1, None, "redacted"),
        ("expired", "a", 3, "expired v3", ""),
    ]


_TAGS = "memory_key, version, value_withheld, tags"
_ASIDE = "startsWith(memory_key, 'aside')"


@needs_clickhouse
def test_the_history_serves_the_tags_about_a_text_only_with_the_versions_value() -> None:
    """Fails when the history serves the note or a label tag of a version it withholds the
    value of (a `high` key's, one at or below an expiry's, a redacted one), a label a
    caller spelled in capitals or after a space and a tag that holds a label's prefix past
    its start among them, drops another tag of it, serves a people tag of a `high` key, or
    drops a tag of a version it serves the value of."""
    assert _read(_stated(HISTORY), _TAGS, _ASIDE) == [
        ("aside", 1, "", ASIDE),
        ("aside-lapsed", 1, "redacted", WITHOUT_TEXT),
        ("aside-lapsed", 2, "redacted", WITHOUT_TEXT),
        ("aside-lapsed", 3, "", ASIDE),
        ("aside-scrubbed", 1, "redacted", WITHOUT_TEXT),
        ("aside-secret", 1, "sensitive", WITHOUT_TEXT),
        ("aside-spelled", 1, "redacted", ["deploy"]),
    ]


@needs_clickhouse
def test_the_memories_view_serves_the_tags_about_a_text_only_with_the_rows_value() -> None:
    """Fails when the view serves the note or a label tag of a `high` or a redacted head,
    a label a caller spelled in capitals or after a space and a tag that holds a label's
    prefix past its start among them, drops another tag of it, serves a people tag of a
    `high` head, or drops a tag of a head it serves the value of."""
    assert _read(_stated(MEMORIES), _TAGS, _ASIDE) == [
        ("aside", 1, "", ASIDE),
        ("aside-lapsed", 3, "", ASIDE),
        ("aside-scrubbed", 1, "redacted", WITHOUT_TEXT),
        ("aside-secret", 1, "sensitive", WITHOUT_TEXT),
        ("aside-spelled", 1, "redacted", ["deploy"]),
    ]


@needs_clickhouse
@pytest.mark.parametrize("name", [MEMORIES, HISTORY])
def test_the_columns_are_those_of_the_view_before(name: str) -> None:
    """Fails when a column of a view changed its name, its place or its type, or the view
    gained one: a query written against the view before reads the same columns."""
    before = _migration_view(BEFORE[name], name).replace(f"loom.{name}", "loom.before", 1)
    rows = clickhouse_local.run(
        [*TABLES, _stated(name), before],
        "SELECT table, groupArray((name, type)) AS columns FROM "
        "(SELECT table, name, type FROM system.columns WHERE database = 'loom' "
        f"AND table IN ('{name}', 'before') ORDER BY table, position) GROUP BY table",
    )
    columns = {r["table"]: r["columns"] for r in rows}
    assert columns["before"] and columns[name] == columns["before"]

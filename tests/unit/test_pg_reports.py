"""The knowledge reports' Postgres table (schemas/pg_migrations/131_knowledge_reports.sql)
and its row codec (server/knowledge/store/pg_reports.py): the table holds the ClickHouse
columns with `person_keys` and `copied_at`, its constraints and partial indexes are the
domain's lists, no trigger is created, and a row written and read back is the row
ClickHouse answers, words with a NUL included. What the statements do to rows is in
tests/integration/test_pg_reports_erasure.py."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from server.core import pg
from server.core.errors import ValidationError
from server.erasure.domain.person_keys import person_keys
from server.erasure.store import predicates
from server.knowledge.domain import reports as rules
from server.knowledge.store import pg_reports, reports

MIGRATION = Path(__file__).resolve().parents[2] / "schemas/pg_migrations/131_knowledge_reports.sql"
SQL = MIGRATION.read_text()
NOW = datetime(2026, 1, 2, 3, 4, 5, 678_901)


def _row(**cols: Any) -> dict[str, Any]:
    """A report row as the ClickHouse store answers it."""
    row: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "-",
        "user_id": "U1",
        "session_id": "-",
        "report_id": "r1",
        "version": 2,
        "kind": "incorrect",
        "state": "taken",
        "target_kind": "memory",
        "target_key": "k",
        "target_version": 3,
        "target_sha256": "ab",
        "target_copy": "",
        "problem": "the value is wrong",
        "suggested_correction": "",
        "run_id": "",
        "evidence": ["gap:1"],
        "related": [],
        "reporter": "Ann",
        "assignee": "bob",
        "reason": "",
        "reason_by": "-",
        "resolution_revision": "",
        "resolution_kind": "",
        "resolution_key": "",
        "resolution_agent": "",
        "search": "",
        "resolution_action": "",
        "remove_what": "",
        "actor": "human:bob",
        "written_by": "bob",
        "source_class": "user",
        "created_at": NOW,
        "updated_at": NOW,
    }
    return {**row, **cols}


def _table_body() -> str:
    return SQL.split("CREATE TABLE IF NOT EXISTS loom.knowledge_reports (", 1)[1].split("\n)", 1)[0]


def _check(column: str) -> set[str]:
    """The values a column's CHECK admits."""
    match = re.search(
        rf"\b{column} text[^,]*?CHECK \({column} IN \(([^)]*)\)\)", _table_body(), re.S
    )
    assert match, column
    return set(re.findall(r"'([^']*)'", match.group(1)))


def test_the_table_holds_the_clickhouse_columns_and_the_keys() -> None:
    declared = re.findall(r"^    (\w+) ", _table_body(), re.M)
    assert declared[:-1] == [*reports.COLUMNS, "person_keys", "copied_at"]
    assert declared[-1] == "PRIMARY"
    assert "PRIMARY KEY (org, namespace, report_id)" in SQL


def test_the_migration_creates_no_trigger() -> None:
    # A cell in enforced gets its org triggers from `cell_triggers.ensure`, as every table.
    assert "TRIGGER" not in SQL.upper()


def test_each_check_lists_the_domains_values() -> None:
    assert _check("kind") == set(get_args(rules.ReportKind))
    assert _check("state") == set(get_args(rules.ReportState))
    assert _check("target_kind") == {"", *get_args(rules.TargetKind)}
    assert _check("remove_what") == {"", *get_args(rules.RemoveWhat)}


def test_the_taken_removal_index_writes_its_predicate_as_literals() -> None:
    """The removal requests an admin or an erasure holds taken: a read that names the kind
    and the state as literals can use it under a generic plan."""
    assert "remove" in get_args(rules.ReportKind) and "taken" in get_args(rules.ReportState)
    index = SQL.split("knowledge_reports_taken_removals", 1)[1].split(";", 1)[0]
    assert "(org, namespace, report_id)" in index
    assert index.strip().endswith("WHERE kind = 'remove' AND state = 'taken'")


def test_the_open_indexes_write_the_open_states_as_literals() -> None:
    """A generic plan uses a partial index only when its statement writes the index's
    predicate, so each open index spells the domain's open states."""
    states = set(get_args(rules.ReportState))
    assert set(rules.OPEN_STATES) | rules.FINAL_STATES == states
    assert not set(rules.OPEN_STATES) & rules.FINAL_STATES
    literal = "state IN (" + ", ".join(f"'{s}'" for s in rules.OPEN_STATES) + ")"
    assert re.findall(r"WHERE (state IN \([^)]*\))", SQL) == [literal] * 3


def test_the_keys_hold_every_name_the_user_rule_reads() -> None:
    read = set(re.findall(r"lowerUTF8\((\w+)\)", predicates.REPORT_PERSON))
    assert read == set(rules.PERSON_COLUMNS)


def test_a_rows_keys_are_its_names_folded_under_its_org() -> None:
    row = _row(user_id="Üser", reporter="Ann", assignee="", reason_by="-", written_by="ann")
    assert rules.row_person_keys(row) == ["o/ann", "o/üser"]
    assert person_keys("o", ["", "-", "B", "b"]) == ["o/b"]


def test_a_row_round_trips_as_clickhouse_answers_it() -> None:
    action = rules.resolution_action_text("declined", "", "not mine")
    row = _row(
        problem="nul \x00 here",
        reason="why",
        search='{"op":"memory.search"}',
        kind="remove",
        remove_what="my_words",
        resolution_action=action,
    )
    values = pg_reports._values(row)
    stored = dict(zip(pg_reports._STORED, values, strict=True))
    # The words are JSON text; search and the action are stored as the writer gave them.
    assert stored["problem"] == json.dumps("nul \x00 here") and "\x00" not in stored["problem"]
    assert stored["suggested_correction"] == '""'
    assert stored["search"] == '{"op":"memory.search"}'
    assert stored["resolution_action"] == action and stored["remove_what"] == "my_words"
    assert stored["person_keys"] == ["o/ann", "o/bob", "o/u1"]
    # Cut to the millisecond, as DateTime64(3) holds it.
    assert stored["created_at"].microsecond == 678_000 and stored["created_at"].tzinfo
    back = pg_reports._out(stored)
    assert back == {**row, "created_at": NOW.replace(microsecond=678_000)} | {
        "updated_at": NOW.replace(microsecond=678_000)
    }


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("namespace", "a\x00b"),
        ("reporter", "\ud800"),
        ("evidence", ["gap:1", "x\x00"]),
        ("search", "\x00"),
    ],
)
def test_text_postgres_cannot_store_is_refused_naming_its_column(column: str, value: Any) -> None:
    row = _row(**{column: value})
    with pytest.raises(ValidationError, match=f"^{column} holds") as refused:
        pg_reports.refuse_unstorable(row)
    assert refused.value.extra["field"] == column
    assert not pg_reports.copyable(row)


def test_words_postgres_cannot_store_as_text_are_written() -> None:
    row = _row(problem="\x00 é字", reason="\ud800 é")
    pg_reports.refuse_unstorable(row)
    assert pg_reports.copyable(row)
    stored = dict(zip(pg_reports._STORED, pg_reports._values(row), strict=True))
    # A NUL is escaped and the rest kept in UTF-8. Words with a lone surrogate are stored
    # ASCII-escaped, as UTF-8 cannot encode it.
    assert stored["problem"] == '"\\u0000 é字"' and not pg.unstorable(stored["problem"])
    assert stored["reason"] == '"\\ud800 \\u00e9"' and not pg.unstorable(stored["reason"])
    back = pg_reports._out(stored)
    assert (back["problem"], back["reason"]) == ("\x00 é字", "\ud800 é")


def test_words_keep_their_utf8() -> None:
    """Text Postgres stores is not escaped, so it costs its UTF-8 bytes in a page and a
    TOAST value and reads as itself from psql."""
    words = "é 字 😀 \n"
    stored = dict(zip(pg_reports._STORED, pg_reports._values(_row(problem=words)), strict=True))
    assert stored["problem"] == '"é 字 😀 \\n"'
    assert pg_reports._out(stored)["problem"] == words


def test_a_count_past_bigint_is_refused_and_not_copied() -> None:
    row = _row(target_version=2**63)
    with pytest.raises(ValidationError, match="^target_version is larger") as refused:
        pg_reports.refuse_unstorable(row)
    assert refused.value.extra["field"] == "target_version"
    assert not pg_reports.copyable(row)
    assert pg_reports.copyable(_row(target_version=2**63 - 1))


def test_an_update_binds_every_column_and_matches_the_version_read() -> None:
    sql = pg_reports._UPDATE_AT_VERSION
    n = len(pg_reports._STORED)
    for i, column in enumerate(pg_reports._STORED):
        if column not in pg_reports.KEY:
            assert f"{column} = ${i + 1}," in sql or f"{column} = ${i + 1} WHERE" in sql
    assert sql.endswith(
        f"WHERE org = $1 AND namespace = $2 AND report_id = $6 AND version = ${n + 1} RETURNING 1"
    )

"""`loom doctor --rollback-to`: a rollback below the label releases is refused while bot
writers, labelled state, working-memory blocks stored in a shadow, derived rows that carry
removals, rows whose label carries items (below the release whose writes keep a row's items,
too) or link target checks that carry removals exist, below the release that leaves a kept
version beside the shared one while such a pair exists, below the release that reads a
source's disclosure option while a source turned it off, and below the releases that hold a
conversation turn or a capture's turns in a derived shadow while one is held there, and
below the release that erases an import's chunks stored with no user in a shadow while one
is stored under a label, in a shadow or in the target with a removal; it warns while
per-item reads an older build cannot erase are held or a bot keeps contexts apart, and never
passes on a store it could not read. The registered bots and the blocks come from the store
that holds them, and a writer's age from ClickHouse's clock."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shlex
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import bot_flags, machines
from server.cli import bots as bot_cli
from server.cli import doctor, doctor_rollback
from server.cli.doctor import FAIL, PASS, WARN
from server.core import instances, pg
from server.core.label_scope import (
    CAPTURE_TURNS_MIGRATION,
    CARRYING_DERIVED,
    DERIVED_LABEL_MIGRATION,
    IMPORT_CHUNKS_MIGRATION,
    KEPT_SIDES_MIGRATION,
    LABEL_READER_MIGRATION,
    LABELLED_BLOCKS_MIGRATION,
    LABELLED_TABLES,
    LINE_PER_ITEM_MIGRATION,
    PER_ITEM_LABEL_MIGRATION,
    PER_ITEM_MIGRATION,
    PER_ITEM_WRITE_MIGRATION,
    QUESTION_READERS_MIGRATION,
    TURN_PER_ITEM_MIGRATION,
    WRITE_LABELS_MIGRATION,
)
from server.identity.app import account_admin
from server.knowledge.domain.link_checks import LINK_CHECK_LABELS_MIGRATION, LINK_CHECKS_MIGRATION
from server.knowledge.domain.source_controls import DISCLOSURE_MIGRATION
from server.memory.domain.change_requests import LABEL_MIGRATION as CHANGE_LABELS_MIGRATION
from server.settings import settings
from server.tasks.store import pg_task_outbox
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, ddl_less_vector_codec, run

BETWEEN = LABEL_READER_MIGRATION + 1  # a target that reads labels and does not write them
BELOW = LABEL_READER_MIGRATION - 1


class FakeCH:
    """Answers each doctor statement by what it reads."""

    def __init__(
        self,
        *,
        bots: list[dict[str, Any]] | None = None,
        ledger: list[dict[str, Any]] | None = None,
        audit: list[dict[str, Any]] | None = None,
        shadow: int = 0,
        removed: int = 0,
        defaults: int = 0,
        blocks: list[dict[str, Any]] | None = None,
        derived: int = 0,
        per_item: int = 0,
        item_sets: bool = False,
        item_reads: bool = False,
        line_table: str = "",
        question_lines: int = 0,
        check_removals: int = 0,
        kept: int = 0,
        disclosure_off: int = 0,
        off_rows: list[dict[str, Any]] | None = None,
        turns: bool = False,
        capture_turns: bool = False,
        import_chunks: bool = False,
        change_asks: bool = False,
        broken: str = "",
    ) -> None:
        self.bots, self.ledger, self.audit = bots or [], ledger or [], audit or []
        self.blocks = blocks or []
        self.shadow, self.removed, self.defaults, self.broken = shadow, removed, defaults, broken
        self.derived = derived
        # Rows of label set 7, which carries items, in each table's shadows; label set 9
        # carries none, and 8 carries items no row names any more.
        self.per_item, self.item_sets = per_item, item_sets or bool(per_item)
        # The one table of `doctor_rollback._LINE_TABLES` that holds a line with items.
        self.item_reads, self.line_table = item_reads, line_table
        # Whether a conversation turn carries a label set, and a capture's evidence row or
        # chunk is stored in a shadow.
        self.turns, self.capture_turns = turns, capture_turns
        # Whether an import's chunk is stored with no user under a label: in a shadow, or
        # in the target with a removal.
        self.import_chunks = import_chunks
        # Whether a change, waiting or decided, holds an ask whose label names something.
        self.change_asks = change_asks
        self.line_reads: list[str] = []
        self.question_lines = question_lines
        self.check_removals = check_removals
        # Kept versions beside a shared one, all in the first keyed table read.
        self.kept = kept
        self.kept_sent: list[str] = []
        self.kept_tables: list[str] = []
        self.disclosure_off = disclosure_off
        # The controls rows that turn disclosure off, as read without the registry.
        self.off_rows = off_rows or []
        self.tables: list[str] = []
        self.derived_tables: list[str] = []
        self.sent: list[str] = []
        self.by_set: list[str] = []

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.sent.append(sql)
        if self.broken and self.broken in sql:
            raise ConnectionError("connection refused")
        if sql.startswith(doctor_rollback._LABELLED_TURN):
            return [{"1": 1}] if self.turns else []
        if sql == doctor_rollback._SHADOW_TURNS:
            return [{"1": 1}] if self.capture_turns else []
        if sql == doctor_rollback._LABELLED_IMPORTS:
            return [{"1": 1}] if self.import_chunks else []
        if sql == doctor_rollback._LABELLED_ASKS:
            return [{"1": 1}] if self.change_asks else []
        if "FROM loom.run_reads" in sql:
            return [{"1": 1}] if self.item_reads else []
        if "kind = 'question'" in sql:
            return [{"n": self.question_lines}]
        if "input_namespaces" in sql:
            self.kept_sent.append(sql)
            self.kept_tables.append(sql.split("FROM ", 1)[1].split()[0])
            assert params == {"suffix": "~derived", "person": "user:", "kept": "#kept"}
            return [{"n": self.kept if not self.kept_tables[1:] else 0}]
        if "FROM loom.label_sets" in sql:
            return [{"label_set_id": "7"}, {"label_set_id": "8"}] if self.item_sets else []
        if "WHERE item_set_id != 0" in sql:
            table = sql.split("FROM ", 1)[1].split()[0]
            self.line_reads.append(table)
            return [{"1": 1}] if table == self.line_table else []
        if "GROUP BY label_set_id" in sql:
            self.by_set.append(sql.split("FROM ", 1)[1].split()[0])
            assert params["suffix"] == "~derived"
            return [{"label_set_id": "7", "n": self.per_item}, {"label_set_id": "9", "n": 5}]
        if "machine_identities" in sql and "isolates_contexts = 1" in sql:
            return [b for b in self.bots if b["isolates_contexts"]]
        if "machine_identities" in sql:
            return self.bots
        if "agent_events" in sql:
            return self.ledger
        if "audit_log" in sql:
            return self.audit
        if "namespace_label_settings" in sql:
            return [{"n": self.defaults}]
        if "knowledge_source_controls" in sql:
            return [{"n": self.disclosure_off}] if "count()" in sql else self.off_rows
        if "block_key" in sql:
            assert params["suffix"] == "~derived"
            return self.blocks
        if "holder_removed" in sql:
            return [{"n": min(self.check_removals, 1)}]
        if "shadow_rows" not in sql:
            self.derived_tables.append(sql.rsplit("FROM ", 1)[1].removesuffix("FINAL").strip())
            return [{"reach_removed_rows": self.derived if not self.derived_tables[1:] else 0}]
        self.tables.append(sql.rsplit("FROM ", 1)[1].strip())
        assert params["suffix"] == "~derived"
        shadow = self.shadow if not self.tables[1:] else 0
        return [{"shadow_rows": shadow, "reach_removed_rows": self.removed if shadow else 0}]


def _lines(target: int, ch: FakeCH, **kw: Any) -> dict[str, tuple[str, str]]:
    out = doctor_rollback.rollback_checks(target, query=ch, bots=lambda: ch.bots, **kw)
    return {name: (grade, detail) for name, grade, detail in out}


def _bot(name: str, **cols: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "name": name,
        "ns_roles": [["notes", "writer"], ["docs", "viewer"]],
        "companion_writer": "",
        "declares_derivation": 0,
        "platform_admin": 0,
        "isolates_contexts": 0,
        **cols,
    }


def test_the_target_line_and_the_upgrade_guide_name_every_release_the_check_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a bound the check compares a target with is missing from `RELEASES`, or
    a release is missing from the target line or the upgrade guide's rollback section."""
    source = Path(doctor_rollback.__file__).read_text()
    # Below each bound a line runs; at or above the last one, the target line alone.
    bounds = {*re.findall(r"target_schema (?:<|>=) (\w+_MIGRATION)", source)}
    covered = {migration for migration, _what in doctor_rollback.RELEASES}
    assert {getattr(doctor_rollback, name) for name in bounds} == covered
    monkeypatch.setattr(instances, "schema_version", lambda: KEPT_SIDES_MIGRATION)
    detail = doctor_rollback._target_line(BELOW)[2]
    guide = Path(__file__).parents[2] / "docs" / "operations" / "upgrades.md"
    section = guide.read_text().split("### Rolling back below the label releases\n", 1)[1]
    intro = section.split("```", 1)[0]
    for migration in covered:
        assert f"from migration {migration}" in detail
        assert f"(migration {migration})" in intro


def test_a_target_that_reads_an_asks_label_checks_nothing_more() -> None:
    ch = FakeCH(
        bots=[_bot("x")],
        derived=1,
        per_item=1,
        item_reads=True,
        line_table="loom.tasks",
        question_lines=1,
        check_removals=1,
        kept=1,
        disclosure_off=1,
        turns=True,
        capture_turns=True,
        import_chunks=True,
        change_asks=True,
    )
    lines = _lines(CHANGE_LABELS_MIGRATION, ch)
    assert list(lines) == ["rollback_target"]
    assert lines["rollback_target"][0] == PASS
    assert ch.sent == []


@pytest.mark.parametrize("target", [CAPTURE_TURNS_MIGRATION, IMPORT_CHUNKS_MIGRATION - 1])
def test_below_the_import_chunks_release_an_imports_chunk_apart_fails(target: int) -> None:
    """A build whose user erasure matches an imported chunk with no user, and its links,
    under the shadow's name alone would leave one whose parent row lies in the target and
    pass its census, and one that names a chunk in the target by every link at its position
    would name it by the links of one a removal hides. Nothing else is read for a target
    that erases a capture's turns."""
    ch = FakeCH(bots=[_bot("x")], per_item=1, turns=True, capture_turns=True, import_chunks=True)
    lines = _lines(target, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_import_chunks"]
    assert grade == FAIL and f"below migration {IMPORT_CHUNKS_MIGRATION}" in detail
    assert ch.sent == [doctor_rollback._LABELLED_IMPORTS, doctor_rollback._LABELLED_ASKS]
    assert _lines(target, FakeCH())["rollback_import_chunks"] == (
        PASS,
        "no imported chunk with no user is labelled",
    )
    unread = _lines(target, FakeCH(broken="FROM loom.memory_chunks"))
    grade, detail = unread["rollback_import_chunks"]
    assert grade == FAIL and detail.startswith("could not read")


@pytest.mark.parametrize(
    "target",
    [IMPORT_CHUNKS_MIGRATION, CHANGE_LABELS_MIGRATION - 1],
    ids=["import-chunks", "below-this-release"],
)
def test_below_the_ask_label_release_a_labelled_ask_fails(target: int) -> None:
    """A build that reads no ask's label would show the asked text to every reader of the
    memory and accept a waiting one under the deciding person's label alone. A decision
    keeps its asks, so the line sends the operator to roll forward."""
    ch = FakeCH(
        bots=[_bot("x")],
        per_item=1,
        turns=True,
        capture_turns=True,
        import_chunks=True,
        change_asks=True,
    )
    lines = _lines(target, ch)
    assert list(lines) == ["rollback_target", "rollback_change_request_labels"]
    grade, detail = lines["rollback_change_request_labels"]
    assert grade == FAIL and f"below migration {CHANGE_LABELS_MIGRATION}" in detail
    assert detail.endswith("roll forward instead.") and "Reject" not in detail
    assert ch.sent == [doctor_rollback._LABELLED_ASKS]
    assert _lines(target, FakeCH())["rollback_change_request_labels"] == (
        PASS,
        "no change request ask carries a label",
    )
    unread = _lines(target, FakeCH(broken="FROM loom.memory_change_requests"))
    grade, detail = unread["rollback_change_request_labels"]
    assert grade == FAIL and detail.startswith("could not read")


def _ask(fingerprint: str, requester: str, version: int = 1, **cols: Any) -> str:
    """One row of a change of one memory, by its columns besides the key."""
    names = ", ".join(cols)
    values = ", ".join(repr(v) if not isinstance(v, list) else str(v) for v in cols.values())
    return (
        "INSERT INTO loom.memory_change_requests (org, namespace, memory_id, fingerprint, "
        f"requester, action, asked_at, version, {names}) VALUES ('acme', 'eng', "
        f"'00000000-0000-0000-0000-000000000001', '{fingerprint * 64}', '{requester}', "
        f"'text', '2026-01-02 00:00:00', {version}, {values})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("rows", "found"),
    [
        ([_ask("a", "r1", label_set_id=7)], True),
        ([_ask("a", "r1", reach_removed=["hr#3:everyone"])], True),
        ([_ask("a", "r1", label_recorded=1)], False),
        ([_ask("a", "r1", label_recorded=1), _ask("a", "r2", label_set_id=7)], True),
        (
            [
                _ask("a", "r1", label_set_id=7),
                _ask("a", "", state="rejected", decided_at="2026-01-03 00:00:00"),
            ],
            True,
        ),
        (
            [
                _ask("a", "r1", label_set_id=7),
                _ask("a", "", state="accepted", decided_at="2026-01-03 00:00:00"),
            ],
            True,
        ),
        (
            [
                _ask("a", "r1", label_set_id=7),
                _ask("a", "", state="accepted", decided_at="2026-01-01 00:00:00"),
            ],
            True,
        ),
        ([_ask("a", "r1", label_recorded=1), _ask("b", "r1", label_set_id=7)], True),
        ([_ask("a", "r1", label_set_id=7), _ask("a", "r1", 2, label_recorded=1)], False),
    ],
    ids=[
        "set",
        "removal",
        "unlabelled",
        "one-ask-of-two",
        "rejected",
        "accepted-since",
        "asked-again",
        "another-change",
        "replaced-unlabelled",
    ],
)
def test_the_change_asks_read_finds_a_labelled_ask_waiting_or_decided(
    rows: list[str], found: bool
) -> None:
    """Fails when the read misses a stored ask whose label names a set or a removal, the
    ask of a decided change too, or counts an unlabelled change or an ask a newer version
    without a label replaced."""
    out = clickhouse_local.run(
        [ddl("memory_change_requests"), *rows], doctor_rollback._LABELLED_ASKS, {}
    )
    assert len(out) == found


@pytest.mark.parametrize("target", [TURN_PER_ITEM_MIGRATION, CAPTURE_TURNS_MIGRATION - 1])
def test_below_the_capture_turns_release_a_captures_turn_in_a_shadow_fails(target: int) -> None:
    """A build whose session erasure reads a session's evidence rows in its target alone and
    deletes none of its chunks, and whose person erasure leaves the turns stored beside a
    fact it erases, would leave a capture's turns stored apart behind and pass its census."""
    ch = FakeCH(bots=[_bot("x")], per_item=1, turns=True, capture_turns=True)
    lines = _lines(target, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_capture_turns"]
    assert grade == FAIL and f"below migration {CAPTURE_TURNS_MIGRATION}" in detail
    assert ch.sent == [
        doctor_rollback._SHADOW_TURNS,
        doctor_rollback._LABELLED_IMPORTS,
        doctor_rollback._LABELLED_ASKS,
    ]
    assert _lines(target, FakeCH())["rollback_capture_turns"] == (
        PASS,
        "no capture's turns are stored in a shadow",
    )
    unread = _lines(target, FakeCH(broken="FROM loom.memory_evidence"))
    grade, detail = unread["rollback_capture_turns"]
    assert grade == FAIL and detail.startswith("could not read")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("table", "namespace", "source", "found"),
    [
        ("memory_evidence", "eng", "", False),
        ("memory_evidence", "eng~derived", "", True),
        ("memory_chunks", "eng", "memory.set_from_messages:s1", False),
        ("memory_chunks", "eng~derived", "memory.set_from_messages:s1", True),
        ("memory_chunks", "eng~derived", "memory.set:k1", False),
    ],
    ids=["target-turn", "shadow-turn", "target-chunk", "shadow-chunk", "shadow-long-value"],
)
def test_the_capture_turns_read_finds_a_captures_turn_in_a_shadow_alone(
    table: str, namespace: str, source: str, found: bool
) -> None:
    """Fails when the read counts a target's evidence row or chunk, which every build
    erases, or a long value's chunk in a shadow, which no capture stored; or misses a
    capture's evidence row or raw-turn chunk stored in a derived shadow, which an older
    build's session erasure would leave once the session's evidence rows are gone."""
    sha = "0" * 64
    seeds = {
        "memory_evidence": "INSERT INTO loom.memory_evidence"
        " (org, namespace, agent, session_id, content, content_sha256)"
        f" VALUES ('acme', '{namespace}', 'a', 's1', 'turn', '{sha}')",
        "memory_chunks": "INSERT INTO loom.memory_chunks"
        " (org, namespace, agent, session_id, content, content_sha256, source_url)"
        f" VALUES ('acme', '{namespace}', 'a', 's1', 'turn', '{sha}', '{source}')",
    }
    tables = [ddl("memory_evidence"), ddl_less_vector_codec("memory_chunks")]
    rows = clickhouse_local.run([*tables, seeds[table]], doctor_rollback._SHADOW_TURNS, {})
    assert len(rows) == found


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("namespace", "user", "source", "removed", "found"),
    [
        ("eng", "-", "okf:import", "", False),
        ("eng~derived", "u1", "okf:import", "", False),
        ("eng", "u1", "okf:import", "'hb#0:everyone'", False),
        ("eng~derived", "-", "memory.set_from_messages:s1", "", False),
        ("eng~derived", "-", "okf:import", "", True),
        ("eng", "-", "okf:import", "'hb#0:everyone'", True),
    ],
    ids=["target", "user-bound", "user-bound-removal", "capture", "no-user-import", "removal"],
)
def test_the_import_chunks_read_finds_an_imports_labelled_no_user_chunk_alone(
    namespace: str, user: str, source: str, removed: str, found: bool
) -> None:
    """Fails when the read counts an unlabelled imported chunk in the target or one bound to
    a user, which every build erases and names by its own links, or a capture's chunk; or
    misses an imported chunk with no user in a derived shadow, which an older build's user
    erasure leaves, or one carrying a removal in the target, whose links an older build
    names another chunk at its position by."""
    seed = (
        "INSERT INTO loom.memory_chunks (org, namespace, agent, user_id, session_id, content,"
        " content_sha256, source_url, reach_removed) VALUES"
        f" ('acme', '{namespace}', 'a', '{user}', 's1', 'text', '{'0' * 64}', '{source}',"
        f" [{removed}])"
    )
    tables = [ddl_less_vector_codec("memory_chunks")]
    rows = clickhouse_local.run([*tables, seed], doctor_rollback._LABELLED_IMPORTS, {})
    assert len(rows) == found


def test_a_target_whose_checks_carry_removals_checks_the_kept_versions_and_option() -> None:
    ch = FakeCH(
        bots=[_bot("x")],
        derived=1,
        per_item=1,
        item_reads=True,
        line_table="loom.tasks",
        question_lines=1,
        check_removals=1,
    )
    lines = _lines(LINK_CHECK_LABELS_MIGRATION, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_kept_sides",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_kept_sides"] == (PASS, "no kept version stands beside a shared one")


def test_a_target_that_serves_question_lines_checks_the_kept_versions_and_link_checks() -> None:
    ch = FakeCH(
        bots=[_bot("x")],
        derived=1,
        per_item=1,
        item_reads=True,
        line_table="loom.tasks",
        question_lines=1,
    )
    lines = _lines(QUESTION_READERS_MIGRATION, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_kept_sides",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_link_check_labels"] == (PASS, "no link target check carries removals")


@pytest.mark.parametrize(
    "target", [LINK_CHECKS_MIGRATION, PER_ITEM_MIGRATION, LINK_CHECK_LABELS_MIGRATION - 1]
)
def test_below_the_link_check_release_a_check_that_carries_removals_fails(target: int) -> None:
    """An older build rewrites a check row without its removals, and its report counts the
    link for every admin."""
    ch = FakeCH(check_removals=3)
    grade, detail = _lines(target, ch)["rollback_link_check_labels"]
    assert grade == FAIL and detail.startswith("Link target checks carry removals.")
    assert f"below migration {LINK_CHECK_LABELS_MIGRATION}" in detail
    assert "Roll forward instead." in detail
    [sql] = [q for q in ch.sent if "holder_removed" in q]
    assert "notEmpty(reach_removed) OR notEmpty(holder_removed)" in sql and "LIMIT 1" in sql


def test_a_target_without_link_target_checks_reads_none() -> None:
    """A build without the table neither rewrites nor reports a check row: a rollback to it
    truncates the table, so no line reads it."""
    ch = FakeCH(check_removals=3)
    lines = _lines(LINK_CHECKS_MIGRATION - 1, ch)
    assert "rollback_link_check_labels" not in lines
    assert not [q for q in ch.sent if "holder_removed" in q]


def test_an_unread_link_check_store_fails() -> None:
    ch = FakeCH(broken="holder_removed")
    grade, detail = _lines(PER_ITEM_MIGRATION, ch)["rollback_link_check_labels"]
    assert grade == FAIL and detail.startswith("could not read the link target checks")


@pytest.mark.parametrize("target", [BELOW, PER_ITEM_WRITE_MIGRATION, KEPT_SIDES_MIGRATION - 1])
def test_below_the_kept_sides_release_a_kept_version_beside_a_shared_one_fails(
    target: int,
) -> None:
    """An older build reads a kept version beside the shared version of its key as the
    key's other version, and its next write or delete of the shared one removes it."""
    ch = FakeCH(kept=2)
    grade, detail = _lines(target, ch)["rollback_kept_sides"]
    assert grade == FAIL
    assert detail.startswith("2 kept version(s) stand beside the shared version of their key")
    assert f"below migration {KEPT_SIDES_MIGRATION} reads each as its key's other" in detail
    assert ch.kept_tables == ["loom.memory", "loom.working_memory", "loom.documents"]


def test_an_unread_kept_version_fails() -> None:
    ch = FakeCH(kept=1, broken="input_namespaces")
    grade, detail = _lines(PER_ITEM_WRITE_MIGRATION, ch)["rollback_kept_sides"]
    assert grade == FAIL and detail.startswith("could not read the kept versions")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_only_a_live_kept_version_beside_a_live_row_under_its_row_key_counts() -> None:
    """Fails when a kept version is counted beside a row of another user, beside a deleted
    row, or once deleted itself, or when a labelled row that is not kept is counted: none
    of those is a kept version an older build removes in passing. A writer identity's kept
    version counts as a person's does."""
    kept, labelled = "['r1#0', 'user:p1@example.com#kept']", "['r1#0']"
    rows = [
        ("notes~derived", "-", "k1", 1, "NULL", kept),
        ("notes", "-", "k1", 1, "NULL", "[]"),
        ("notes~derived", "p1@example.com", "k2", 1, "NULL", kept),
        ("notes", "-", "k2", 1, "NULL", "[]"),
        ("notes~derived", "-", "k3", 1, "NULL", kept),
        ("notes", "-", "k3", 1, "NULL", "[]"),
        ("notes", "-", "k3", 2, "now()", "[]"),
        ("notes~derived", "-", "k4", 1, "NULL", labelled),
        ("notes", "-", "k4", 1, "NULL", "[]"),
        ("notes~derived", "-", "k5", 1, "NULL", kept),
        ("notes~derived", "-", "k5", 2, "now()", kept),
        ("notes", "-", "k5", 1, "NULL", "[]"),
        ("notes~derived", "-", "k6", 1, "NULL", "['user:bot:helper#kept']"),
        ("notes", "-", "k6", 1, "NULL", "[]"),
    ]
    seed = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "value, version, tombstoned_at, input_namespaces) VALUES "
        + ", ".join(
            f"('acme', '{n}', 'a', '{u}', '-', '{k}', 'v', {v}, {t}, {e})"
            for n, u, k, v, t, e in rows
        )
    )
    params = {"suffix": "~derived", "person": "user:", "kept": "#kept"}
    sql = doctor_rollback._kept_beside(*doctor_rollback._KEPT_SIDES[0])
    (row,) = clickhouse_local.run([ddl("memory"), seed], sql, params)
    assert int(row["n"]) == 2


@pytest.mark.parametrize("target", [DISCLOSURE_MIGRATION, TURN_PER_ITEM_MIGRATION - 1])
def test_below_the_turn_release_a_turn_that_carries_items_fails(target: int) -> None:
    """A build that holds no turn in its thread's derived shadow folds a kept turn into a
    summary every reader of the thread reads, and leaves it behind with its session."""
    ch = FakeCH(bots=[_bot("x")], per_item=1, line_table="loom.tasks", turns=True)
    lines = _lines(target, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_conversation_turns"]
    assert grade == FAIL and f"below migration {TURN_PER_ITEM_MIGRATION}" in detail
    assert _lines(target, FakeCH())["rollback_conversation_turns"][0] == PASS
    unread = _lines(target, FakeCH(broken="FROM loom.conversations"))
    grade, detail = unread["rollback_conversation_turns"]
    assert grade == FAIL and detail.startswith("could not read")


def test_a_target_that_reads_labelled_blocks_checks_the_derived_and_per_item_rows() -> None:
    ch = FakeCH(bots=[_bot("x")], blocks=[{**_block(1), "total": 1}])
    lines = _lines(LABELLED_BLOCKS_MIGRATION, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_derived_state",
        "rollback_per_item_rows",
        "rollback_kept_sides",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_derived_state"] == (PASS, "no derived row carries removals")
    # The link ends are written from the links by their view: each link counted once. A
    # shadow document's mark episodes are served by no build below the derived release.
    left_out = {"loom.item_link_ends", "loom.document_marks"}
    assert sorted(ch.derived_tables) == sorted(CARRYING_DERIVED - left_out)


def test_a_target_that_writes_labels_checks_the_blocks_and_the_carried_rows() -> None:
    lines = _lines(WRITE_LABELS_MIGRATION, FakeCH(bots=[_bot("x")]))
    assert list(lines) == [
        "rollback_target",
        "rollback_labelled_blocks",
        "rollback_derived_state",
        "rollback_per_item_rows",
        "rollback_kept_sides",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_labelled_blocks"][0] == PASS


@pytest.mark.parametrize("target", [LABELLED_BLOCKS_MIGRATION, BETWEEN, BELOW])
def test_below_the_derived_release_a_derived_row_with_removals_fails(target: int) -> None:
    grade, detail = _lines(target, FakeCH(derived=2))["rollback_derived_state"]
    assert grade == FAIL and detail.startswith("2 derived row(s) and 0 Postgres thread head(s)")
    assert "conversation.update" in detail and "roll forward" in detail


def test_a_postgres_thread_head_with_removals_fails() -> None:
    lines = _lines(LABELLED_BLOCKS_MIGRATION, FakeCH(), pg_heads=lambda: 3)
    grade, detail = lines["rollback_derived_state"]
    assert grade == FAIL and detail.startswith("0 derived row(s) and 3 Postgres thread head(s)")


def test_unread_derived_rows_fail() -> None:
    def unread() -> int:
        raise ConnectionError("connection refused")

    lines = _lines(LABELLED_BLOCKS_MIGRATION, FakeCH(), pg_heads=unread)
    grade, detail = lines["rollback_derived_state"]
    assert grade == FAIL and detail.startswith("could not read the derived rows")


def _block(n: int, **identity: str) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "notes~derived",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "block_key": f"k{n:03d}",
        **identity,
    }


def test_a_working_memory_block_in_a_shadow_fails_by_name() -> None:
    """Fails when a rollback below the labelled blocks release passes while a block is
    stored in a shadow, which the older build does not read and drops the text of at its
    next write to the block."""
    ch = FakeCH(blocks=[{**_block(1), "total": 1}])
    grade, detail = _lines(WRITE_LABELS_MIGRATION, ch)["rollback_labelled_blocks"]
    assert grade == FAIL
    assert detail.startswith("1 working-memory block(s) are stored in a derived shadow")
    assert "acme/notes/a/-/-/-/k001" in detail and "~derived" not in detail.split(": ", 1)[1]
    blocks = [sql for sql in ch.sent if "block_key" in sql and sql not in ch.kept_sent]
    assert len(blocks) == 1 and "tombstoned_at IS NULL" in blocks[0]


def test_a_block_is_named_by_the_identity_its_delete_takes() -> None:
    """Fails when two blocks that share a key under different people or runs print as one
    name, or when a name leaves out a field `working_memory.delete` needs to find it."""
    ch = FakeCH(
        blocks=[
            {**_block(1, user_id="ana"), "total": 2},
            {**_block(1, session_id="s1", run_id="cc-s1"), "total": 2},
        ]
    )
    detail = _lines(WRITE_LABELS_MIGRATION, ch)["rollback_labelled_blocks"][1]
    assert "org/namespace/agent/user_id/session_id/run_id/block_key" in detail
    assert "acme/notes/a/ana/-/-/k001, acme/notes/a/-/s1/cc-s1/k001" in detail


def test_blocks_past_the_read_are_counted() -> None:
    ch = FakeCH(blocks=[{**_block(i), "total": 130} for i in range(100)])
    detail = _lines(WRITE_LABELS_MIGRATION, ch)["rollback_labelled_blocks"][1]
    assert detail.startswith("130 working-memory block(s)")
    assert "k019" in detail and "k020" not in detail and "and 110 more" in detail


def test_an_unread_block_store_fails() -> None:
    lines = _lines(WRITE_LABELS_MIGRATION, FakeCH(broken="working_memory"))
    grade, detail = lines["rollback_labelled_blocks"]
    assert grade == FAIL and detail.startswith("could not read")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_only_a_live_block_of_a_shadow_is_named() -> None:
    """Fails when a block retired by its tombstone, or one stored under its namespace, is
    named as a block the older build would not read."""
    seed = (
        "INSERT INTO loom.working_memory (org, namespace, agent, user_id, session_id, run_id, "
        "block_key, content, version, tombstoned_at) VALUES "
        "('acme', 'notes~derived', 'a', '-', '-', '-', 'live', 'x', 1, NULL), "
        "('acme', 'notes~derived', 'a', '-', '-', '-', 'gone', 'x', 1, NULL), "
        "('acme', 'notes~derived', 'a', '-', '-', '-', 'gone', '', 2, now()), "
        "('acme', 'notes', 'a', '-', '-', '-', 'plain', 'x', 1, NULL)"
    )
    rows = clickhouse_local.run(
        [ddl("working_memory"), seed],
        doctor_rollback._SHADOW_BLOCKS,
        {"suffix": "~derived"},
    )
    assert [(r["block_key"], int(r["total"])) for r in rows] == [("live", 1)]


def test_under_postgres_the_blocks_are_read_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Conn:
        async def fetch(self, sql: str, suffix: str) -> list[dict[str, Any]]:
            assert "right(namespace, length($1)) = $1" in sql and suffix == "~derived"
            return [{**_block(1), "total": 1}]

    def pg_read(read: Any) -> Any:
        import asyncio

        return asyncio.run(read(Conn()))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor_rollback, "_doctor_pg_read", pg_read)
    ch = FakeCH(blocks=[_block(9)])
    grade, detail = doctor_rollback._labelled_blocks_line(ch)[1:]
    assert grade == FAIL and "acme/notes/a/-/-/-/k001" in detail
    assert ch.sent == []  # the ClickHouse copy is never read


@pytest.mark.parametrize("target", [LINE_PER_ITEM_MIGRATION, QUESTION_READERS_MIGRATION - 1])
def test_below_the_question_release_a_question_line_fails(target: int) -> None:
    """A build that reads task lines but not a question's serves a kept or labelled
    question to every reader of its inbox; it checks nothing else but the kept versions,
    the link target checks and the disclosure option. The last schema version below the
    question release is checked too."""
    ch = FakeCH(
        bots=[_bot("x")],
        derived=1,
        per_item=1,
        item_reads=True,
        line_table="loom.tasks",
        question_lines=1,
    )
    lines = _lines(target, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_kept_sides",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_question_lines"]
    assert grade == FAIL and f"below migration {QUESTION_READERS_MIGRATION}" in detail
    assert _lines(target, FakeCH())["rollback_question_lines"][0] == PASS
    broken = FakeCH(broken="FROM loom.task_events")
    unread = _lines(target, broken)["rollback_question_lines"]
    assert unread[0] == FAIL and unread[1].startswith("could not read")


@pytest.mark.parametrize("target", [PER_ITEM_WRITE_MIGRATION, LINE_PER_ITEM_MIGRATION])
def test_under_postgres_a_question_line_postgres_holds_fails(
    monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    """Below the question release: an answer kept for another identity on a question asked
    with no line leaves no item set on the row, and its event may still wait in the outbox,
    so neither the task lines nor ClickHouse show it; the twin's question read does."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if sql == doctor_rollback._PG_QUESTION_LINE else []

    out = doctor_rollback.rollback_checks(target, query=FakeCH(), pg_query=twin)
    grades = {n: g for n, g, _ in out}
    assert grades["rollback_question_lines"] == FAIL
    assert grades.get("rollback_task_lines", PASS) == PASS


def test_the_question_read_finds_an_answer_its_rows_line_does_not_cover() -> None:
    """An answer kept for another identity, or carrying items its question does not,
    leaves the question's own line, possibly none, on the row: the statements match the
    outcome's key, which a quote in the answer's note cannot spell."""
    kept = {"choice": "a", "kept_for": "kim@example.com", "answer_set": 9, "note": ""}
    labelled = {"choice": "a", "answer_set": 9, "note": ""}
    quoted = json.dumps({"choice": "a", "note": 'it said "answer_set": 9'}, sort_keys=True)
    pattern = doctor_rollback._HELD_ANSWER
    assert all(pattern in json.dumps(o, sort_keys=True) for o in (kept, labelled))
    assert pattern not in quoted
    assert f"'{pattern}'" in doctor_rollback._QUESTION_LINES
    assert f"'{pattern}'" in doctor_rollback._PG_QUESTION_LINE


@pytest.mark.parametrize("target", [PER_ITEM_WRITE_MIGRATION, LINE_PER_ITEM_MIGRATION - 1])
@pytest.mark.parametrize("table", doctor_rollback._LINE_TABLES)
def test_below_the_line_release_a_line_that_carries_items_fails(target: int, table: str) -> None:
    """A build that reads no task or run line serves a kept or labelled line's text to
    every reader of its inbox, run board or run."""
    ch = FakeCH(bots=[_bot("x")], per_item=1, item_reads=True, line_table=table)
    lines = _lines(target, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_kept_sides",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_task_lines"]
    assert grade == FAIL and f"below migration {LINE_PER_ITEM_MIGRATION}" in detail
    none = FakeCH()
    assert _lines(target, none)["rollback_task_lines"][0] == PASS
    assert none.line_reads == list(doctor_rollback._LINE_TABLES)  # each table, once
    unread = _lines(target, FakeCH(broken="FROM loom.run_state"))["rollback_task_lines"]
    assert unread[0] == FAIL and unread[1].startswith("could not read")


@pytest.mark.parametrize("held", doctor_rollback._PG_TASK_LINES)
def test_under_postgres_a_task_line_postgres_holds_fails(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """ClickHouse may not yet hold a task Postgres committed, or an event its outbox has
    not sent, so the twin is read too."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if sql == held else []

    out = doctor_rollback.rollback_checks(PER_ITEM_WRITE_MIGRATION, query=FakeCH(), pg_query=twin)
    assert {n: g for n, g, _ in out}["rollback_task_lines"] == FAIL


@pytest.mark.parametrize(("item_set_id", "found"), [(0, False), (7, True), (2**63 + 5, True)])
def test_the_outbox_read_matches_an_unsent_event_whose_line_carries_items(
    item_set_id: int, found: bool
) -> None:
    """The outbox's statement matches the event's JSON text as `pg_task_outbox.encode`
    writes it, whatever its note quotes; a cast to jsonb would refuse the escaped NUL."""
    (pattern,) = re.findall(r"row ~ '([^']+)'", doctor_rollback._PG_TASK_LINES[1])
    note = 'quotes "item_set_id": 9 and a NUL \x00'
    event = {"task_id": uuid.UUID(int=1), "ts": datetime.now(UTC), "note": note}
    text = pg_task_outbox.encode({**event, "item_set_id": item_set_id})
    assert "\\u0000" in text
    assert bool(re.search(pattern, text)) is found


def test_a_target_that_leaves_kept_versions_beside_checks_the_disclosure_option_and_turns() -> None:
    ch = FakeCH(
        bots=[_bot("x")],
        derived=1,
        per_item=1,
        item_reads=True,
        line_table="loom.tasks",
        question_lines=1,
        check_removals=1,
        kept=1,
    )
    lines = _lines(KEPT_SIDES_MIGRATION, ch)
    assert list(lines) == [
        "rollback_target",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_disclosure_off"] == (PASS, "no source turned disclosure off")


@pytest.mark.parametrize("target", [BELOW, PER_ITEM_WRITE_MIGRATION, DISCLOSURE_MIGRATION - 1])
def test_below_the_disclosure_release_a_source_set_off_fails(target: int) -> None:
    """An older build writes a source's controls without the option, which reads back as
    the default once the deployment rolls forward: the source allows disclosure again."""
    grade, detail = _lines(target, FakeCH(disclosure_off=2))["rollback_disclosure_off"]
    assert grade == FAIL and detail.startswith("2 source(s) turned disclosure off")
    assert f"below migration {DISCLOSURE_MIGRATION}" in detail
    broken = FakeCH(broken="knowledge_source_controls")
    grade, detail = _lines(target, broken)["rollback_disclosure_off"]
    assert grade == FAIL and detail.startswith("could not read")


def _source(name: str, source_id: str) -> dict[str, Any]:
    return {"org": "acme", "namespace": "kb", "source_name": name, "source_id": source_id}


def test_under_postgres_only_a_registered_sources_option_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Postgres authority holds the registry, read on its connection with the controls
    rows' ids as the one argument: a controls row whose source is no longer registered
    under its id, removed or added again under a new one, holds nothing back, since every
    build reads it as the default."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    live, removed, old = (str(n) * 8 + "-0000-4000-8000-" + "0" * 12 for n in (1, 2, 3))
    fetched: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append((sql, *args))
        return [_source("wiki", live), _source("handbook", "4" * 8 + live[8:])]

    conn = SimpleNamespace(fetch=fetch)
    monkeypatch.setattr(
        doctor_rollback, "_doctor_pg_read", lambda read, **_: asyncio.run(read(conn))
    )
    off = [_source("wiki", live), _source("archive", removed), _source("handbook", old)]
    out = doctor_rollback.rollback_checks(DISCLOSURE_MIGRATION - 1, query=FakeCH(off_rows=off))
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_disclosure_off"]
    assert grade == FAIL and detail.startswith("1 source(s) turned disclosure off")
    assert fetched == [(doctor_rollback._PG_ACTIVE_SOURCES, sorted([live, removed, old]))]
    out = doctor_rollback.rollback_checks(DISCLOSURE_MIGRATION - 1, query=FakeCH(off_rows=off[1:]))
    assert {n: g for n, g, _ in out}["rollback_disclosure_off"] == PASS


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_removed_sources_option_holds_no_rollback_back() -> None:
    """Run on clickhouse-local: fails when the count takes a controls row whose source is
    no longer registered under its id (removed, or added again under a new one), which
    no build reads as `off`, so the line would fail for good."""
    ids = {n: str(n) * 8 + "-0000-4000-8000-" + "0" * 12 for n in range(1, 5)}
    sources = "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, active, "
    sources += "version) VALUES " + ", ".join(
        f"('acme', 'kb', '{name}', '{ids[n]}', {active}, {version})"
        for name, n, active, version in [
            ("wiki", 1, 1, 1),
            ("archive", 2, 1, 1),
            ("archive", 2, 0, 2),
            ("handbook", 4, 1, 1),
        ]
    )
    controls = "INSERT INTO loom.knowledge_source_controls (org, namespace, source_name, "
    controls += "source_id, disclosure) VALUES " + ", ".join(
        f"('acme', 'kb', '{name}', '{ids[n]}', '{option}')"
        for name, n, option in [
            ("wiki", 1, "off"),
            ("archive", 2, "off"),
            ("handbook", 3, "off"),
            ("notes", 1, ""),
        ]
    )
    setup = [ddl("knowledge_sources"), ddl("knowledge_source_controls"), sources, controls]
    assert [int(r["n"]) for r in run(setup, doctor_rollback._DISCLOSURE_OFF)] == [1]


@pytest.mark.parametrize("target", [PER_ITEM_MIGRATION, PER_ITEM_WRITE_MIGRATION - 1])
def test_below_the_write_gate_a_row_whose_label_carries_items_fails(target: int) -> None:
    """A build that reads such rows but writes over them without their items would store a
    revision, consolidation, declassification or copy for every reader of the target."""
    lines = _lines(target, FakeCH(bots=[_bot("x")], derived=1, per_item=1, item_reads=True))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_kept_sides",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    grade, detail = lines["rollback_per_item_rows"]
    assert grade == FAIL and detail.startswith(f"{len(LABELLED_TABLES)} shadow row(s)")
    assert "carry per-item entries; an older build drops those entries when it writes" in detail
    assert f"below migration {PER_ITEM_WRITE_MIGRATION}" in detail
    assert f"below migration {PER_ITEM_LABEL_MIGRATION}" not in detail
    assert _lines(target, FakeCH(item_sets=True))["rollback_per_item_rows"][0] == PASS


def test_a_target_that_checks_items_checks_the_per_item_rows_reads_and_context_flag() -> None:
    lines = _lines(PER_ITEM_LABEL_MIGRATION, FakeCH(bots=[_bot("x")], derived=1, per_item=1))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_kept_sides",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_per_item_rows"][0] == FAIL
    assert lines["rollback_per_item_reads"] == (PASS, "no per-item read is held")
    assert lines["rollback_isolating_bots"] == (PASS, "no bot keeps contexts apart")


def test_a_target_at_the_derived_release_checks_the_per_item_rows_reads_and_flag() -> None:
    lines = _lines(DERIVED_LABEL_MIGRATION, FakeCH(bots=[_bot("x")], derived=1))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_kept_sides",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
        "rollback_link_check_labels",
        "rollback_disclosure_off",
        "rollback_conversation_turns",
        "rollback_capture_turns",
        "rollback_import_chunks",
        "rollback_change_request_labels",
    ]
    assert lines["rollback_per_item_rows"][0] == PASS


@pytest.mark.parametrize("target", [BELOW, PER_ITEM_LABEL_MIGRATION, PER_ITEM_MIGRATION - 1])
def test_below_the_item_reads_release_held_item_reads_warn(target: int) -> None:
    """An older build purges a document without deleting its item reads, which name the
    people who read it, so they stay until they expire."""
    grade, detail = _lines(target, FakeCH(item_reads=True))["rollback_per_item_reads"]
    assert grade == WARN and detail.startswith("per-item reads are held, and a build below")
    assert f"below migration {PER_ITEM_MIGRATION}" in detail
    assert "run_reads_retention_days" in detail


def test_an_unread_item_read_record_warns() -> None:
    ch = FakeCH(broken="FROM loom.run_reads")
    grade, detail = _lines(PER_ITEM_LABEL_MIGRATION, ch)["rollback_per_item_reads"]
    assert grade == WARN and detail.startswith("could not read")


@pytest.mark.parametrize("target", [BELOW, WRITE_LABELS_MIGRATION, PER_ITEM_MIGRATION - 1])
def test_below_the_item_reads_release_a_bot_that_keeps_contexts_apart_warns(target: int) -> None:
    """An older build refuses the tokens that carry the flag until they expire: each such
    bot is named with the command that restores the flag after the roll-forward."""
    ch = FakeCH(bots=[_bot("x", isolates_contexts=1), _bot("y")])
    grade, detail = _lines(target, ch)["rollback_isolating_bots"]
    assert grade == WARN and detail.startswith("1 bot(s) keep contexts apart")
    assert f"below migration {PER_ITEM_MIGRATION} refuses (503 bot_flags_pending)" in detail
    assert "restart each one's jobs" in detail
    assert (
        "x: `loom bot create --name x --org acme --namespace-role notes=writer "
        "--namespace-role docs=viewer --isolates-contexts --replace`"
    ) in detail
    assert "y:" not in detail


def test_an_unread_context_flag_warns() -> None:
    ch = FakeCH(broken="isolates_contexts = 1")
    grade, detail = _lines(PER_ITEM_LABEL_MIGRATION, ch)["rollback_isolating_bots"]
    assert grade == WARN and detail.startswith("could not read")


@pytest.mark.parametrize("target", [BELOW, BETWEEN, PER_ITEM_LABEL_MIGRATION - 1])
def test_below_the_per_item_release_a_row_whose_label_carries_items_fails(target: int) -> None:
    ch = FakeCH(per_item=2)
    grade, detail = _lines(target, ch)["rollback_per_item_rows"]
    # Two rows in each table carry label set 7; the rows of set 9 carry no items.
    assert grade == FAIL and detail.startswith(f"{2 * len(LABELLED_TABLES)} shadow row(s)")
    assert f"below migration {PER_ITEM_LABEL_MIGRATION}" in detail
    assert sorted(ch.by_set) == sorted(LABELLED_TABLES)


def test_an_item_set_no_row_carries_passes() -> None:
    """An item set outlives the rows that carried it: erasing those rows clears the line."""
    assert _lines(BETWEEN, FakeCH(item_sets=True))["rollback_per_item_rows"][0] == PASS


def test_without_a_label_set_that_carries_items_no_table_is_read() -> None:
    ch = FakeCH()
    assert _lines(BETWEEN, ch)["rollback_per_item_rows"][0] == PASS
    assert ch.by_set == []


@pytest.mark.parametrize("broken", ["FROM loom.label_sets", "GROUP BY label_set_id"])
def test_an_unread_per_item_label_fails(broken: str) -> None:
    ch = FakeCH(per_item=1, broken=broken)
    grade, detail = _lines(BETWEEN, ch)["rollback_per_item_rows"]
    assert grade == FAIL and detail.startswith("could not read")


@pytest.mark.parametrize("held", [True, False])
def test_under_postgres_any_label_set_that_carries_items_fails(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """ClickHouse may not yet hold a row the Postgres authority committed, so no shadow row
    is counted there: a label set that carries items fails the line by itself."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    asked: list[str] = []

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked.append(sql)
        return [{"?column?": 1}] if held and sql != doctor_rollback._PG_ISOLATING_BOTS else []

    ch = FakeCH()
    out = doctor_rollback.rollback_checks(DERIVED_LABEL_MIGRATION, query=ch, pg_query=twin)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_per_item_rows"]
    assert asked == [
        doctor_rollback._PG_ITEM_LABEL_SET,
        doctor_rollback._PG_KEPT_LABEL_SET,
        doctor_rollback._PG_ITEM_READS,
        doctor_rollback._PG_ISOLATING_BOTS,
        # The task lines' reads stop at the first that finds one.
        *doctor_rollback._PG_TASK_LINES[: 1 if held else None],
        doctor_rollback._PG_QUESTION_LINE,
    ]
    assert ch.by_set == [] and ch.kept_tables == []
    if held:
        assert grade == FAIL and detail.startswith("label sets carry per-item entries")
        assert f"below migration {PER_ITEM_LABEL_MIGRATION}" in detail
    else:
        assert grade == PASS


@pytest.mark.parametrize("held", [True, False])
def test_under_postgres_any_item_read_warns(monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    """An older build neither erases nor expires a row of the Postgres table that holds
    the item reads, so one row of it warns and says how to remove them;
    ClickHouse holds none under that authority and is not read."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if held and sql == doctor_rollback._PG_ITEM_READS else []

    ch = FakeCH(item_reads=True)
    out = doctor_rollback.rollback_checks(PER_ITEM_LABEL_MIGRATION, query=ch, pg_query=twin)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_per_item_reads"]
    if held:
        assert grade == WARN and detail.startswith("per-item reads are held in")
        assert f"below migration {PER_ITEM_MIGRATION} never erases or expires" in detail
        assert "deleting every row of loom.run_read_items" in detail
        assert "run_reads_retention_days" not in detail
    else:
        assert grade == PASS


def test_under_postgres_the_bots_that_keep_contexts_apart_are_read_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Postgres authority holds the bots: the line reads them there, and ClickHouse's
    copy, which may name another bot, is not read for them."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        flagged = _bot("x", isolates_contexts=True)
        return [flagged] if sql == doctor_rollback._PG_ISOLATING_BOTS else []

    ch = FakeCH(bots=[_bot("z", isolates_contexts=1)])
    out = doctor_rollback.rollback_checks(PER_ITEM_LABEL_MIGRATION, query=ch, pg_query=twin)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_isolating_bots"]
    assert grade == WARN and "x: `loom bot create --name x" in detail and "z:" not in detail


@pytest.mark.parametrize("held", [True, False])
def test_under_postgres_any_label_set_with_a_kept_entry_fails(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """ClickHouse may not yet hold a row the Postgres authority committed, so no kept
    version is counted there: a label set that holds a kept entry fails the line by
    itself."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    asked: list[str] = []

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked.append(sql)
        return [{"?column?": 1}] if held else []

    ch = FakeCH(kept=1)
    out = doctor_rollback.rollback_checks(QUESTION_READERS_MIGRATION, query=ch, pg_query=twin)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_kept_sides"]
    assert asked == [doctor_rollback._PG_KEPT_LABEL_SET] and ch.kept_tables == []
    if held:
        assert grade == FAIL and detail.startswith("label sets hold kept entries")
    else:
        assert grade == PASS


def test_under_postgres_an_unread_twin_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("connection refused")

    out = doctor_rollback.rollback_checks(DERIVED_LABEL_MIGRATION, query=FakeCH(), pg_query=twin)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_per_item_rows"]
    assert grade == FAIL and detail.startswith("could not read")


def test_an_idle_registered_bot_passes_and_is_named_with_its_commands() -> None:
    lines = _lines(BETWEEN, FakeCH(bots=[_bot("x")]))
    assert lines["rollback_bot_writers"][0] == PASS
    grade, detail = lines["rollback_registered_writers"]
    assert grade == WARN
    assert "loom bot disable --name x" in detail
    assert (
        "loom bot create --name x --org acme --namespace-role notes=writer "
        "--namespace-role docs=viewer --replace"
    ) in detail
    assert "--companion-writer" not in detail and "--declares-derivation" not in detail
    assert "--isolates-contexts" not in detail
    assert "rollback_label_state" not in lines


def test_the_recreate_command_keeps_the_label_flags() -> None:
    bot = _bot("x", companion_writer="y", declares_derivation=1)
    detail = _lines(BETWEEN, FakeCH(bots=[bot]))["rollback_registered_writers"][1]
    assert "--companion-writer y --declares-derivation --replace" in detail


def test_the_recreate_command_keeps_every_setting_of_the_registry_row() -> None:
    """Fails when the printed command leaves out a setting the registry row holds away
    from `loom bot create`'s default: the bot re-created from it would come back with a
    wider token lifetime, another CI trust or no delegation. Its key is a file the
    registry does not hold, so the line asks for it beside the command."""
    bot = _bot(
        "ci",
        issuer="https://ci.example.com",
        audience="loom",
        claims={"repository": "acme/app", "ref": "refs/heads/*"},
        jwks_uri="https://ci.example.com/keys",
        max_token_s=600,
        agent_claim="agent_id",
        max_agents=50,
        max_access_token_s=900,
        acting_for="strict",
        delegation="consented",
        redirect_uris=["https://app.example.com/back"],
        has_key=1,
    )
    detail = _lines(BETWEEN, FakeCH(bots=[bot]))["rollback_registered_writers"][1]
    assert (
        "`loom bot create --name ci --org acme --namespace-role notes=writer "
        "--namespace-role docs=viewer --issuer https://ci.example.com --audience loom "
        "--jwks-uri https://ci.example.com/keys --max-token-age 600 --agent-claim agent_id "
        "--max-agents 50 --max-access-token-ttl 900 --acting-for strict "
        "--delegation consented --claim 'ref=refs/heads/*' --claim repository=acme/app "
        "--redirect-uri https://app.example.com/back --replace` plus `--public-key` and "
        "its public key file"
    ) in detail
    plain = _bot("x", acting_for="", max_token_s=3600, max_access_token_s=3600, max_agents=1000)
    detail = _lines(BETWEEN, FakeCH(bots=[plain]))["rollback_registered_writers"][1]
    assert "--namespace-role docs=viewer --replace`, and its jobs" in detail


# Each flag and attribute a bot that can write may carry, as its registry row stores it.
_FLAGS: dict[str, dict[str, Any]] = {
    "require_audience": {"require_audience": 1},
    "reads_as": {"reads_as": ["eng.wiki", "ops"]},
    "audience_groups": {"audience_groups": ["group:eng", "group:ops"]},
    "acting_for": {"acting_for": "strict"},
    "delegation": {"delegation": "consented", "redirect_uris": ["https://app.example.com/back"]},
    "companion_writer": {"companion_writer": "y"},
    "declares_derivation": {"declares_derivation": 1},
}
_FLAGS["every flag"] = {k: v for cols in _FLAGS.values() for k, v in cols.items()}


@pytest.mark.parametrize("flag", list(_FLAGS))
def test_the_recreate_command_drops_no_flag_of_the_saved_bot(flag: str, tmp_path: Path) -> None:
    """Fails when `loom bot create --replace` refuses the printed command over the bot's
    saved row for a flag it leaves out, which leaves the operator `--clear-flags`: the bot
    would come back without a flag that narrows it, or without an attribute it uses."""
    saved = _bot("x", has_key=1, **_FLAGS[flag])
    key = tmp_path / "x.pub"
    key.write_bytes(machines.generate_key()[1])
    parser = argparse.ArgumentParser()
    bot_cli.register_bot_cli(parser.add_subparsers())
    words = shlex.split(doctor_rollback._recreate(saved))[1:]  # past `loom`
    _private, bot = bot_cli._bot_from_args(parser.parse_args([*words, "--public-key", str(key)]))
    account_admin._refuse_dropping_flags(saved, bot)
    assert bot_flags.from_row(bot) == bot_flags.from_row(saved)


def test_a_platform_admin_is_listed_with_its_flag() -> None:
    bot = _bot("root", ns_roles=[], platform_admin=1)
    detail = _lines(BETWEEN, FakeCH(bots=[bot]))["rollback_registered_writers"][1]
    assert "loom bot create --name root --org acme --platform-admin --replace" in detail


def test_bots_past_the_read_are_counted() -> None:
    bots = [_bot(f"b{i:03d}", total=130) for i in range(100)]
    detail = _lines(BETWEEN, FakeCH(bots=bots))["rollback_registered_writers"][1]
    assert detail.startswith("130 registered bot(s) can write")
    assert "b019:" in detail and "b020:" not in detail and "and 110 more" in detail


def test_on_clickhouse_the_registry_is_read_there(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = FakeCH(bots=[_bot("x")])
    assert doctor_rollback._registered_bots(ch) == [_bot("x")]
    (sql,) = ch.sent
    assert "platform_admin = 1 OR" in sql and "count() OVER ()" in sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_bot_that_cannot_write_is_not_a_registered_writer() -> None:
    """Fails when a read-only bot, whose every role is held at viewer, or a grants-only
    bot, refused every call but a grant change, is listed as a writer to pause."""
    seed = (
        "INSERT INTO loom.machine_identities (name, org, ns_roles, active, version, "
        "read_only, grants_only) VALUES "
        "('writes', 'acme', [('notes', 'writer')], 1, 1, 0, 0), "
        "('reads', 'acme', [('notes', 'writer')], 1, 1, 1, 0), "
        "('grants', 'acme', [('notes', 'admin')], 1, 1, 0, 1)"
    )
    rows = clickhouse_local.run(
        [ddl("machine_identities"), seed], doctor_rollback._REGISTERED_WRITERS
    )
    assert [(r["name"], int(r["total"])) for r in rows] == [("writes", 1)]


def test_under_postgres_the_registry_is_read_from_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Conn:
        async def fetch(self, sql: str) -> list[dict[str, Any]]:
            assert "jsonb_array_elements(ns_roles)" in sql and "platform_admin OR" in sql
            assert "NOT read_only AND NOT grants_only" in sql
            return [_bot("x", ns_roles='[["notes", "writer"]]', claims='{"ref": "main"}')]

    def pg_read(read: Any) -> Any:
        import asyncio

        return asyncio.run(read(Conn()))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor_rollback, "_doctor_pg_read", pg_read)
    ch = FakeCH(bots=[_bot("stale")])
    (bot,) = doctor_rollback._registered_bots(ch)
    assert (bot["name"], bot["ns_roles"], bot["claims"]) == (
        "x",
        [["notes", "writer"]],
        {"ref": "main"},
    )
    assert ch.sent == []  # the ClickHouse copy is never read


def test_an_unread_registry_lists_no_command(monkeypatch: pytest.MonkeyPatch) -> None:
    def unread() -> list[dict[str, Any]]:
        raise ConnectionError("connection refused")

    out = doctor_rollback.rollback_checks(BETWEEN, query=FakeCH(), bots=unread)
    lines = {name: (grade, detail) for name, grade, detail in out}
    grade, detail = lines["rollback_registered_writers"]
    assert grade == WARN and "could not read the registered bots" in detail
    assert "loom bot create" not in detail


def test_the_recreate_command_keeps_the_context_flag() -> None:
    bot = _bot("x", isolates_contexts=1)
    detail = _lines(BETWEEN, FakeCH(bots=[bot]))["rollback_registered_writers"][1]
    assert "--namespace-role docs=viewer --isolates-contexts --replace" in detail


def test_a_ledger_writer_inside_the_quiet_period_fails_by_name() -> None:
    ch = FakeCH(ledger=[{"org": "acme", "writer": "bot:x", "age_ms": 30_000}])
    grade, detail = _lines(BETWEEN, ch)["rollback_bot_writers"]
    assert grade == FAIL
    assert "bot:x" in detail and "600 seconds" in detail
    # The age is ClickHouse's: a skewed operator clock never makes a writer quiet.
    writers = [sql for sql in ch.sent if "agent_events" in sql or "audit_log" in sql]
    assert len(writers) == 2
    assert all("toUnixTimestamp64Milli(now64(3)) - " in sql for sql in writers)


def test_an_audit_row_alone_fails_too() -> None:
    ch = FakeCH(audit=[{"org": "acme", "writer": "process:sa:y", "age_ms": 1_000}])
    grade, detail = _lines(BETWEEN, ch)["rollback_bot_writers"]
    assert grade == FAIL and "sa:y" in detail


def test_a_writer_in_the_ledger_and_the_audit_rows_is_one_writer() -> None:
    """Fails when the ledger's subject and the audit row's actor, the subject with its
    kind's prefix, are two writers: one bot is counted and named twice."""
    ch = FakeCH(
        ledger=[{"org": "acme", "writer": "sa:x", "age_ms": 30_000}],
        audit=[{"org": "acme", "writer": "process:sa:x", "age_ms": 1_000}],
    )
    grade, detail = _lines(BETWEEN, ch)["rollback_bot_writers"]
    assert grade == FAIL and detail.startswith("1 bot writer(s)")
    assert "sa:x" in detail and "process:" not in detail


@pytest.mark.parametrize(
    "op",
    [
        "memory.set",
        "memory.bulk_set",
        "memory.import",
        "knowledge.upsert",
        "knowledge.bulk_add",
        "knowledge.source.worker.put",
        "knowledge.source.worker.put_batch",
        "memory.copy_to",
        "memory.cross_promote",
    ],
)
def test_the_audit_read_takes_every_op_whose_rows_name_the_writer_rule(op: str) -> None:
    """Fails when an op whose audit rows carry a write's writer rule is left out of the
    audit read: a bot that writes only through it, into a namespace whose calls the ledger
    drops, would pass the check. A bulk entry written alone for its label is audited as
    its call's op."""
    assert f"'{op}'" in doctor_rollback._AUDIT_WRITERS


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("table", doctor_rollback._LINE_TABLES)
def test_the_line_read_finds_a_line_with_items_in_each_table(table: str) -> None:
    """Run on clickhouse-local over each table's DDL: a row whose line carries items is
    found, and a row with none is not."""
    name = table.removeprefix("loom.")
    sql = doctor_rollback._TASK_LINE.format(table=table)
    assert run([ddl(name)], sql, {}) == []
    held = run([ddl(name), f"INSERT INTO {table} (item_set_id) VALUES (0), (7)"], sql, {})
    assert len(held) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_bot_that_only_copies_fails_by_name() -> None:
    """Run on clickhouse-local over audit rows: fails when the audit rows of a copy, which
    carry its label's writer rule as a `memory.set` row does, are left out of the read, so
    a bot that only copies would pass the check. A person's copy and a bot's read are not
    writers under the bot rule."""
    audit = [
        ("memory.copy_to", "bot:copier", "bot"),
        ("memory.cross_promote", "bot:promoter", "bot"),
        ("memory.copy_to", "human:alice", "person"),
        ("memory.get", "bot:reader", "bot"),
    ]
    seed = "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id) "
    seed += "VALUES " + ", ".join(
        f"('{op}', 'acme', 'notes', '{actor}', '{json.dumps({'writer_rule': rule})}', '')"
        for op, actor, rule in audit
    )
    fake = FakeCH()

    def query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return (
            run([ddl("audit_log"), seed], sql, params) if "audit_log" in sql else fake(sql, params)
        )

    out = doctor_rollback.rollback_checks(BETWEEN, query=query, bots=lambda: fake.bots)
    grade, detail = {name: (g, d) for name, g, d in out}["rollback_bot_writers"]
    assert grade == FAIL and detail.startswith("2 bot writer(s)")
    assert "bot:copier" in detail and "bot:promoter" in detail


def test_writers_outside_the_quiet_period_pass_and_are_listed() -> None:
    ch = FakeCH(ledger=[{"org": "acme", "writer": "bot:x", "age_ms": 3_600_000}])
    lines = _lines(BETWEEN, ch, quiet_s=600)
    assert lines["rollback_bot_writers"][0] == PASS
    grade, detail = lines["rollback_recent_writers"]
    assert grade == WARN and "bot:x" in detail


def test_a_quiet_period_longer_than_the_window_reads_back_as_far() -> None:
    """Fails when the writers are read over the shorter window alone: a bot that wrote
    inside the quiet period but before the window is never seen, and the check passes."""
    ch = FakeCH(ledger=[{"org": "acme", "writer": "bot:x", "age_ms": 1_000_000}])
    seen: list[int] = []

    def query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "window" in params:
            seen.append(params["window"])
        return ch(sql, params)

    out = doctor_rollback.rollback_checks(
        BETWEEN, quiet_s=7_200, window_s=600, query=query, bots=lambda: []
    )
    lines = {name: (grade, detail) for name, grade, detail in out}
    assert seen and set(seen) == {7_200}
    grade, detail = lines["rollback_bot_writers"]
    assert grade == FAIL and "bot:x" in detail


def test_more_than_twenty_writers_are_counted_past_the_names() -> None:
    rows = [{"org": "acme", "writer": f"bot:{i:02d}", "age_ms": 0} for i in range(23)]
    detail = _lines(BETWEEN, FakeCH(ledger=rows))["rollback_bot_writers"][1]
    assert "bot:19" in detail and "bot:20" not in detail and "and 3 more" in detail


def test_a_writer_read_cut_at_its_row_limit_counts_at_least() -> None:
    """Fails when a read that stopped at its row limit is counted as every writer: more
    wrote than it read, and the line would undercount them as an exact number."""
    rows = [{"org": "acme", "writer": f"bot:{i:03d}", "age_ms": i} for i in range(100)]
    lines = _lines(BETWEEN, FakeCH(ledger=rows))
    assert lines["rollback_bot_writers"][1].startswith("at least 100 bot writer(s)")
    # The newest are read first: a cut past the quiet period leaves its count exact,
    # and the writers before the window are a lower bound.
    older = [{"org": "acme", "writer": "bot:old", "age_ms": 3_600_000}]
    lines = _lines(BETWEEN, FakeCH(ledger=rows[:99] + older))
    assert lines["rollback_bot_writers"][1].startswith("99 bot writer(s)")
    assert lines["rollback_recent_writers"][1].startswith("at least 1 bot writer(s)")
    whole = _lines(BETWEEN, FakeCH(ledger=rows[:99]))["rollback_bot_writers"][1]
    assert whole.startswith("99 bot writer(s)")


def test_below_the_reader_release_a_shadow_row_fails_with_its_count() -> None:
    ch = FakeCH(shadow=1)
    grade, detail = _lines(BELOW, ch)["rollback_label_state"]
    assert grade == FAIL and detail.startswith("1 shadow row(s)")
    assert sorted(ch.tables) == sorted(LABELLED_TABLES)


def _no_postgres(read: Any) -> Any:
    """The lines that open their own Postgres connection (the blocks' read) fail apart."""
    raise ConnectionError("connection refused")


@pytest.mark.parametrize(("shadow", "removed"), [(1, 0), (0, 2)])
def test_under_postgres_a_labelled_row_postgres_holds_fails(
    monkeypatch: pytest.MonkeyPatch, shadow: int, removed: int
) -> None:
    """Fails when a shadow row or a row with removal entries the Postgres authority
    committed, which ClickHouse has not received yet, leaves the line passing."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor_rollback, "_doctor_pg_read", _no_postgres)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql == doctor_rollback._PG_LABELLED_STATE:
            return [{"shadow_rows": shadow, "reach_removed_rows": removed}]
        return []

    out = doctor_rollback.rollback_checks(
        BELOW, query=FakeCH(), bots=list, pg_heads=lambda: 0, pg_query=twin
    )
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_label_state"]
    assert grade == FAIL
    held = f"Postgres holds {shadow} shadow row(s) and {removed} row(s) with removal entries"
    assert f"{held} ClickHouse may lack" in detail


def test_under_postgres_the_rows_clickhouse_may_lack_are_counted_first() -> None:
    """Fails when ClickHouse is counted before Postgres: a row delivered between the two
    reads would be in neither count, and the line would pass while it exists."""
    order: list[str] = []
    ch = FakeCH()

    def query(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append("clickhouse")
        return ch(sql, params)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert sql == doctor_rollback._PG_LABELLED_STATE
        order.append("postgres")
        return [{"shadow_rows": 0, "reach_removed_rows": 0}]

    assert doctor_rollback._label_state_line(query, twin)[1] == PASS
    assert order[0] == "postgres" and order.count("clickhouse") == len(LABELLED_TABLES) + 1


def test_under_postgres_the_label_state_count_waits_the_scan_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count of every working-memory block and of the undelivered rows is
    cut at the diagnostic bound of a few seconds: on a large deployment the line would
    fail on every run. The other Postgres reads keep that bound."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "doctor_rollback_scan_timeout_s", 321.0)
    waited: dict[str, float | None] = {}

    class Conn:
        def __init__(self, statement_s: float | None) -> None:
            self.statement_s = statement_s

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            waited[sql] = self.statement_s
            if sql == doctor_rollback._PG_LABELLED_STATE:
                return [{"shadow_rows": 0, "reach_removed_rows": 0}]
            return []

    def pg_read(read: Any, *, statement_s: float | None = None) -> Any:
        import asyncio

        return asyncio.run(read(Conn(statement_s)))

    monkeypatch.setattr(doctor_rollback, "_doctor_pg_read", pg_read)
    doctor_rollback.rollback_checks(BELOW, query=FakeCH(), bots=list, pg_heads=lambda: 0)
    assert waited[doctor_rollback._PG_LABELLED_STATE] == 321.0
    assert waited[doctor_rollback._PG_ITEM_LABEL_SET] == doctor._DOCTOR_PG_STATEMENT_S


def test_under_postgres_an_unread_labelled_head_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(doctor_rollback, "_doctor_pg_read", _no_postgres)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql == doctor_rollback._PG_LABELLED_STATE:
            raise ConnectionError("connection refused")
        return []

    out = doctor_rollback.rollback_checks(
        BELOW, query=FakeCH(), bots=list, pg_heads=lambda: 0, pg_query=twin
    )
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_label_state"]
    assert grade == FAIL and detail.startswith("could not read the labelled state")


def test_below_the_reader_release_a_default_label_fails() -> None:
    grade, detail = _lines(BELOW, FakeCH(defaults=1))["rollback_label_state"]
    assert grade == FAIL and "1 namespace default label(s)" in detail


def test_below_the_reader_release_no_labelled_state_passes() -> None:
    assert _lines(BELOW, FakeCH())["rollback_label_state"][0] == PASS


@pytest.mark.parametrize("broken", ["agent_events", "audit_log"])
def test_an_unread_writer_store_fails(broken: str) -> None:
    grade, detail = _lines(BETWEEN, FakeCH(broken=broken))["rollback_bot_writers"]
    assert grade == FAIL and detail.startswith("could not read")


def test_an_unread_label_state_fails() -> None:
    grade, _ = _lines(BELOW, FakeCH(broken="namespace_label_settings"))["rollback_label_state"]
    assert grade == FAIL


# Below the label reader every label line reads; the link target checks' line reads only
# for a target that has the table.
@pytest.mark.parametrize("target", [BELOW, LINK_CHECKS_MIGRATION])
def test_each_statement_asks_clickhouse_for_rows_it_can_parse(
    monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    """Fails when a statement goes to ClickHouse without `FORMAT JSONEachRow`: its answer is
    tab-separated, and every line reads 'could not read'."""
    ch = FakeCH()
    sent: list[str] = []
    waits: dict[str, float] = {}

    def answer(
        _settings: Any, sql: str, params: dict[str, Any], *, timeout_s: float
    ) -> list[dict[str, Any]]:
        sent.append(sql)
        waits[sql] = timeout_s
        return ch(sql.removesuffix(" FORMAT JSONEachRow"), params)

    monkeypatch.setattr(doctor_rollback, "_doctor_ch_query", answer)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "doctor_rollback_scan_timeout_s", 1234.0)
    lines = doctor_rollback.rollback_checks(target)
    assert sent and all(sql.endswith(" FORMAT JSONEachRow") for sql in sent)
    assert not [line for line in lines if "could not read" in line[2]]
    # The bot writers' reads cover weeks of the ledger and the audit rows, and the labelled
    # state reads every row of a table: they wait the scan timeout setting, and the registry
    # reads (its writers, the bots that keep contexts apart and the sources' disclosure
    # options) the doctor's 10 seconds.
    registry = ("machine_identities", "knowledge_source_controls")
    scans = [sql for sql in sent if not any(table in sql for table in registry)]
    assert len(scans) == len(sent) - 3
    assert all(waits[sql] == 1234.0 for sql in scans)
    assert all(waits[sql] == 10.0 for sql in sent if sql not in scans)


def test_a_target_above_this_build_is_no_rollback() -> None:
    lines = _lines(10_000, FakeCH())
    assert lines == {"rollback_target": (FAIL, lines["rollback_target"][1])}


def test_json_carries_the_schema_version_and_the_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda _roles: [])
    monkeypatch.setattr(doctor, "_doctor_problems", list)
    monkeypatch.setattr(
        doctor_rollback,
        "rollback_checks",
        lambda target, *, quiet_s, window_s: [("rollback_target", PASS, f"{target} {quiet_s}")],
    )
    args = argparse.Namespace(rollback_to=BETWEEN, quiet_s=60, writers_window_s=600, json=True)
    assert doctor._cmd_doctor(args) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["schema_version"] == instances.schema_version()
    assert body["checks"] == [{"name": "rollback_target", "grade": PASS, "detail": f"{BETWEEN} 60"}]


def test_a_rollback_check_keeps_the_run_reads_durability_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The doctor's own lines run beside the rollback lines: two ClickHouse replicas of the
    run reads warn, naming the shape."""
    from server.observability.problems import RUN_READS_TWO_REPLICAS

    def ch_query(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "run_reads" in sql
        return [{"engine": "ReplicatedMergeTree", "replicas": 2}]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(doctor, "_doctor_ch_query", ch_query)
    monkeypatch.setattr(
        doctor,
        "_run_doctor_checks",
        lambda _roles: [doctor._doctor_run_reads_durability_check(settings)],
    )
    monkeypatch.setattr(doctor, "_doctor_problems", list)
    monkeypatch.setattr(
        doctor_rollback,
        "rollback_checks",
        lambda target, *, quiet_s, window_s: [("rollback_target", PASS, str(target))],
    )
    args = argparse.Namespace(rollback_to=BETWEEN, quiet_s=60, writers_window_s=600, json=True)
    assert doctor._cmd_doctor(args) == 0
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["run_reads_durability"]["grade"] == WARN
    assert checks["run_reads_durability"]["detail"] == RUN_READS_TWO_REPLICAS
    assert "two ClickHouse replicas" in RUN_READS_TWO_REPLICAS
    assert checks["rollback_target"]["grade"] == PASS


@pytest.mark.parametrize(
    "argv",
    [
        ["--rollback-to", "340", "--quiet-s", "59"],
        ["--rollback-to", "340", "--quiet-s", "86401"],
        ["--rollback-to", "340", "--writers-window-s", "599"],
        ["--rollback-to", "340", "--writers-window-s", "2592001"],
        ["--rollback-to", "x"],
    ],
)
def test_flags_out_of_range_exit_2(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    doctor._add_doctor_flags(parser)
    with pytest.raises(SystemExit) as exited:
        parser.parse_args(argv)
    assert exited.value.code == 2


def test_flag_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = argparse.ArgumentParser()
    doctor._add_doctor_flags(parser)
    args = parser.parse_args(["--rollback-to", "340"])
    asked: list[tuple[int, int]] = []

    def checks(_target: int, *, quiet_s: int, window_s: int) -> list[Any]:
        asked.append((quiet_s, window_s))
        return []

    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda _roles: [])
    monkeypatch.setattr(doctor, "_doctor_problems", list)
    monkeypatch.setattr(doctor_rollback, "rollback_checks", checks)
    args.json = True
    assert doctor._cmd_doctor(args) == 0
    assert asked == [(600, 86_400)]


@pytest.mark.parametrize("argv", [["--quiet-s", "600"], ["--writers-window-s", "3600"]])
def test_a_rollback_flag_without_a_rollback_target_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    """Fails when the flag is accepted and ignored: the operator reads a doctor run with no
    rollback line as a passed rollback check."""
    parser = argparse.ArgumentParser()
    doctor._add_doctor_flags(parser)
    args = parser.parse_args([*argv, "--json"])
    monkeypatch.setattr(doctor, "_run_doctor_checks", lambda _roles: [])
    monkeypatch.setattr(doctor, "_doctor_problems", list)
    assert doctor._cmd_doctor(args) == 1
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert [(c["name"], c["grade"]) for c in checks] == [("rollback_flags", FAIL)]

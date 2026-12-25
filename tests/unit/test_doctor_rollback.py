"""`loom doctor --rollback-to`: a rollback below the label releases is refused while bot
writers, labelled state or rows whose label carries items exist (below the release whose
writes keep a row's items, too), warns while per-item reads an older build cannot erase
are held or a bot keeps contexts apart, and never passes on a store it could not read."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest

from server.cli import doctor, doctor_rollback
from server.cli.doctor import FAIL, PASS, WARN
from server.core import pg
from server.core.label_scope import (
    LABEL_MIGRATION,
    LABEL_READER_MIGRATION,
    LABELLED_TABLES,
    LINE_PER_ITEM_MIGRATION,
    PER_ITEM_LABEL_MIGRATION,
    PER_ITEM_MIGRATION,
    PER_ITEM_WRITE_MIGRATION,
    QUESTION_READERS_MIGRATION,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

NOW_MS = 10_000_000_000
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
        per_item: int = 0,
        item_sets: bool = False,
        item_reads: bool = False,
        task_lines: int = 0,
        question_lines: int = 0,
        broken: str = "",
    ) -> None:
        self.bots, self.ledger, self.audit = bots or [], ledger or [], audit or []
        self.shadow, self.removed, self.defaults, self.broken = shadow, removed, defaults, broken
        # Rows of label set 7, which carries items, in each table's shadows; label set 9
        # carries none, and 8 carries items no row names any more.
        self.per_item, self.item_sets = per_item, item_sets or bool(per_item)
        self.item_reads, self.task_lines = item_reads, task_lines
        self.question_lines = question_lines
        self.tables: list[str] = []
        self.by_set: list[str] = []

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.broken and self.broken in sql:
            raise ConnectionError("connection refused")
        if "FROM loom.run_reads" in sql:
            return [{"1": 1}] if self.item_reads else []
        if "FROM loom.run_state" in sql:
            return [{"n": self.task_lines}]
        if "kind = 'question'" in sql:
            return [{"n": self.question_lines}]
        if "FROM loom.label_sets" in sql:
            return [{"label_set_id": "7"}, {"label_set_id": "8"}] if self.item_sets else []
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
        self.tables.append(sql.rsplit("FROM ", 1)[1].strip())
        assert params["suffix"] == "~derived"
        shadow = self.shadow if not self.tables[1:] else 0
        return [{"shadow_rows": shadow, "reach_removed_rows": self.removed if shadow else 0}]


def _lines(target: int, ch: FakeCH, **kw: Any) -> dict[str, tuple[str, str]]:
    out = doctor_rollback.rollback_checks(target, query=ch, now_ms=NOW_MS, **kw)
    return {name: (grade, detail) for name, grade, detail in out}


def _bot(name: str, **cols: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "name": name,
        "ns_roles": [["notes", "writer"], ["docs", "viewer"]],
        "companion_writer": "",
        "declares_derivation": 0,
        "isolates_contexts": 0,
        **cols,
    }


def test_a_target_that_serves_question_lines_checks_nothing_more() -> None:
    ch = FakeCH(bots=[_bot("x")], per_item=1, item_reads=True, task_lines=1, question_lines=1)
    lines = _lines(QUESTION_READERS_MIGRATION, ch)
    assert list(lines) == ["rollback_target"]
    assert lines["rollback_target"][0] == PASS


def test_below_the_question_release_a_question_line_fails() -> None:
    """A build that reads task lines but not a question's serves a kept or labelled
    question to every reader of its inbox; it checks nothing else."""
    ch = FakeCH(bots=[_bot("x")], per_item=1, item_reads=True, task_lines=1, question_lines=1)
    lines = _lines(LINE_PER_ITEM_MIGRATION, ch)
    assert list(lines) == ["rollback_target", "rollback_question_lines"]
    grade, detail = lines["rollback_question_lines"]
    assert grade == FAIL and f"below migration {QUESTION_READERS_MIGRATION}" in detail
    assert _lines(LINE_PER_ITEM_MIGRATION, FakeCH())["rollback_question_lines"][0] == PASS
    broken = FakeCH(broken="FROM loom.task_events")
    unread = _lines(LINE_PER_ITEM_MIGRATION, broken)["rollback_question_lines"]
    assert unread[0] == FAIL and unread[1].startswith("could not read")


@pytest.mark.parametrize("target", [PER_ITEM_WRITE_MIGRATION, LINE_PER_ITEM_MIGRATION])
def test_under_postgres_a_question_line_postgres_holds_fails(
    monkeypatch: pytest.MonkeyPatch, target: int
) -> None:
    """Below every target: an answer kept for another identity on a question asked with no
    line leaves no item set on the row, and its event may still wait in the outbox, so
    neither the task lines nor ClickHouse show it; the twin's question read does."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if sql == doctor_rollback._PG_QUESTION_LINE else []

    out = doctor_rollback.rollback_checks(target, query=FakeCH(), pg_query=twin, now_ms=NOW_MS)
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
def test_below_the_line_release_a_line_that_carries_items_fails(target: int) -> None:
    """A build that reads no task line serves a kept or labelled line's text to every
    reader of its inbox or run board."""
    lines = _lines(target, FakeCH(bots=[_bot("x")], per_item=1, item_reads=True, task_lines=2))
    assert list(lines) == ["rollback_target", "rollback_task_lines", "rollback_question_lines"]
    grade, detail = lines["rollback_task_lines"]
    assert grade == FAIL and f"below migration {LINE_PER_ITEM_MIGRATION}" in detail
    assert _lines(target, FakeCH())["rollback_task_lines"][0] == PASS
    unread = _lines(target, FakeCH(broken="FROM loom.run_state"))["rollback_task_lines"]
    assert unread[0] == FAIL and unread[1].startswith("could not read")


def test_under_postgres_a_task_line_postgres_holds_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """ClickHouse may not yet hold a task Postgres committed, so the twin is read too."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if sql == doctor_rollback._PG_TASK_LINE else []

    out = doctor_rollback.rollback_checks(
        PER_ITEM_WRITE_MIGRATION, query=FakeCH(), pg_query=twin, now_ms=NOW_MS
    )
    assert {n: g for n, g, _ in out}["rollback_task_lines"] == FAIL


@pytest.mark.parametrize("target", [PER_ITEM_MIGRATION, PER_ITEM_WRITE_MIGRATION - 1])
def test_below_the_write_gate_a_row_whose_label_carries_items_fails(target: int) -> None:
    """A build that reads such rows but writes over them without their items would store a
    revision, consolidation, declassification or copy for every reader of the target."""
    lines = _lines(target, FakeCH(bots=[_bot("x")], per_item=1, item_reads=True))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_task_lines",
        "rollback_question_lines",
    ]
    grade, detail = lines["rollback_per_item_rows"]
    assert grade == FAIL and detail.startswith(f"{len(LABELLED_TABLES)} shadow row(s)")
    assert f"below migration {PER_ITEM_WRITE_MIGRATION}" in detail
    assert f"below migration {PER_ITEM_LABEL_MIGRATION}" not in detail
    assert _lines(target, FakeCH(item_sets=True))["rollback_per_item_rows"][0] == PASS


def test_a_target_that_checks_items_checks_the_per_item_rows_reads_and_context_flag() -> None:
    lines = _lines(PER_ITEM_LABEL_MIGRATION, FakeCH(bots=[_bot("x")], per_item=1))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
    ]
    assert lines["rollback_per_item_rows"][0] == FAIL
    assert lines["rollback_per_item_reads"] == (PASS, "no per-item read is held")
    assert lines["rollback_isolating_bots"] == (PASS, "no bot keeps contexts apart")


def test_a_target_that_writes_labels_checks_only_the_per_item_rows_reads_and_flag() -> None:
    lines = _lines(LABEL_MIGRATION, FakeCH(bots=[_bot("x")]))
    assert list(lines) == [
        "rollback_target",
        "rollback_per_item_rows",
        "rollback_per_item_reads",
        "rollback_isolating_bots",
        "rollback_task_lines",
        "rollback_question_lines",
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


@pytest.mark.parametrize("target", [BELOW, LABEL_MIGRATION, PER_ITEM_MIGRATION - 1])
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
    out = doctor_rollback.rollback_checks(LABEL_MIGRATION, query=ch, pg_query=twin, now_ms=NOW_MS)
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_per_item_rows"]
    assert asked == [
        doctor_rollback._PG_ITEM_LABEL_SET,
        doctor_rollback._PG_ITEM_READS,
        doctor_rollback._PG_ISOLATING_BOTS,
        doctor_rollback._PG_TASK_LINE,
        doctor_rollback._PG_QUESTION_LINE,
    ]
    assert ch.by_set == []
    if held:
        assert grade == FAIL and detail.startswith("label sets carry per-item entries")
        assert f"below migration {PER_ITEM_LABEL_MIGRATION}" in detail
    else:
        assert grade == PASS


@pytest.mark.parametrize("held", [True, False])
def test_under_postgres_any_item_read_warns(monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
    """An older build neither erases nor expires a row of the Postgres table that holds
    the item reads, so one row of it warns with the statement that removes them;
    ClickHouse holds none under that authority and is not read."""
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"?column?": 1}] if held and sql == doctor_rollback._PG_ITEM_READS else []

    ch = FakeCH(item_reads=True)
    out = doctor_rollback.rollback_checks(
        PER_ITEM_LABEL_MIGRATION, query=ch, pg_query=twin, now_ms=NOW_MS
    )
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_per_item_reads"]
    if held:
        assert grade == WARN and detail.startswith("per-item reads are held in")
        assert f"below migration {PER_ITEM_MIGRATION} never erases or expires" in detail
        assert "DELETE FROM loom.run_read_items" in detail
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
    out = doctor_rollback.rollback_checks(
        PER_ITEM_LABEL_MIGRATION, query=ch, pg_query=twin, now_ms=NOW_MS
    )
    grade, detail = {n: (g, d) for n, g, d in out}["rollback_isolating_bots"]
    assert grade == WARN and "x: `loom bot create --name x" in detail and "z:" not in detail


def test_under_postgres_an_unread_twin_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)

    def twin(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("connection refused")

    out = doctor_rollback.rollback_checks(BETWEEN, query=FakeCH(), pg_query=twin, now_ms=NOW_MS)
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


def test_the_recreate_command_keeps_the_context_flag() -> None:
    bot = _bot("x", isolates_contexts=1)
    detail = _lines(BETWEEN, FakeCH(bots=[bot]))["rollback_registered_writers"][1]
    assert "--namespace-role docs=viewer --isolates-contexts --replace" in detail


def test_a_ledger_writer_inside_the_quiet_period_fails_by_name() -> None:
    ch = FakeCH(ledger=[{"org": "acme", "writer": "bot:x", "last_ms": NOW_MS - 30_000}])
    grade, detail = _lines(BETWEEN, ch)["rollback_bot_writers"]
    assert grade == FAIL
    assert "bot:x" in detail and "600 seconds" in detail


def test_an_audit_row_alone_fails_too() -> None:
    ch = FakeCH(audit=[{"org": "acme", "writer": "bot:y", "last_ms": NOW_MS - 1_000}])
    grade, detail = _lines(BETWEEN, ch)["rollback_bot_writers"]
    assert grade == FAIL and "bot:y" in detail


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

    out = doctor_rollback.rollback_checks(BETWEEN, query=query)
    grade, detail = {name: (g, d) for name, g, d in out}["rollback_bot_writers"]
    assert grade == FAIL and detail.startswith("2 bot writer(s)")
    assert "bot:copier" in detail and "bot:promoter" in detail


@pytest.mark.parametrize(
    "op",
    [
        "memory.set",
        "memory.bulk_set",
        "memory.import",
        "knowledge.upsert",
        "knowledge.bulk_add",
        "knowledge.source.worker.put",
    ],
)
def test_the_audit_read_takes_every_op_whose_rows_name_the_writer_rule(op: str) -> None:
    """Fails when an op whose audit rows carry a write's writer rule is left out of the
    audit read: a bot that writes only through it, into a namespace whose calls the ledger
    drops, would pass the check. A bulk entry written alone for its label is audited as
    its call's op."""
    assert f"'{op}'" in doctor_rollback._AUDIT_WRITERS


def test_writers_outside_the_quiet_period_pass_and_are_listed() -> None:
    ch = FakeCH(ledger=[{"org": "acme", "writer": "bot:x", "last_ms": NOW_MS - 3_600_000}])
    lines = _lines(BETWEEN, ch, quiet_s=600)
    assert lines["rollback_bot_writers"][0] == PASS
    grade, detail = lines["rollback_recent_writers"]
    assert grade == WARN and "bot:x" in detail


def test_more_than_twenty_writers_are_counted_past_the_names() -> None:
    rows = [{"org": "acme", "writer": f"bot:{i:02d}", "last_ms": NOW_MS} for i in range(23)]
    detail = _lines(BETWEEN, FakeCH(ledger=rows))["rollback_bot_writers"][1]
    assert "bot:19" in detail and "bot:20" not in detail and "and 3 more" in detail


def test_below_the_reader_release_a_shadow_row_fails_with_its_count() -> None:
    ch = FakeCH(shadow=1)
    grade, detail = _lines(BELOW, ch)["rollback_label_state"]
    assert grade == FAIL and detail.startswith("1 shadow row(s)")
    assert sorted(ch.tables) == sorted(LABELLED_TABLES)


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
    assert body["schema_version"] == doctor._schema_version()
    assert body["checks"] == [{"name": "rollback_target", "grade": PASS, "detail": f"{BETWEEN} 60"}]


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


def test_flag_defaults() -> None:
    parser = argparse.ArgumentParser()
    doctor._add_doctor_flags(parser)
    args = parser.parse_args(["--rollback-to", "340"])
    assert (args.rollback_to, args.quiet_s, args.writers_window_s) == (340, 600, 86_400)

"""loom.answer_feedback as the store writes it: every column a row builder sets is in the
table, no builder sets the stamps the column defaults give, each required column is set,
and the sort key replaces one labeler's label per run."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from server.assistant.domain.feedback import AnswerRecord, CitedItem, FinishedAnswer
from server.assistant.store import feedback as feedback_store

ROOT = Path(__file__).resolve().parents[2]
DDL = (ROOT / "schemas/migrations/408_answer_feedback.sql").read_text()
COLUMNS = set(re.findall(r"^    `(\w+)` ", DDL, re.M))
ANSWER = FinishedAnswer(
    org="acme",
    home="support",
    run_id="assistant-" + "0" * 32,
    answer_sha256="a" * 64,
    namespaces_read=("support", "policies"),
    citations=(CitedItem("memory", "policies", "refunds/window", 3, -1, True),),
    audience="",
)
RECORD = AnswerRecord(
    org="acme",
    home="support",
    run_id=ANSWER.run_id,
    answered_at=datetime(2026, 3, 1),
    answer_sha256="a" * 64,
    namespaces_read=("support", "policies"),
    citations=(),
    audience="group:support-leads",
    user_id="ada@example.com",
    actor="human:ada@example.com",
    retention_days=90,
)


def _rows() -> list[dict[str, object]]:
    answer = feedback_store.answer_row(
        ANSWER,
        user_id="ada@example.com",
        actor="human:ada@example.com",
        answered_at=datetime(2026, 3, 1),
        retention_days=90,
    )
    label = feedback_store.label_row(
        RECORD,
        labeler="bo@example.com",
        labeler_kind="person",
        label="wrong",
        note="",
        fingerprint="",
        user_id="bo@example.com",
        actor="human:bo@example.com",
        source_class="asserted",
    )
    return [answer, label]


def test_each_row_sets_only_columns_of_the_table_and_never_the_stamps() -> None:
    for row in _rows():
        assert set(row) <= COLUMNS, set(row) - COLUMNS
        assert feedback_store.REQUIRED <= set(row)
        assert not {"ts", "version"} & set(row)
    assert {"ts", "version"} <= COLUMNS


def test_the_table_replaces_one_label_per_labeler_and_run_and_expires_by_the_row() -> None:
    assert "ENGINE = ReplacingMergeTree(version)" in DDL
    assert "ORDER BY (org, namespace, run_id, kind, labeler)" in DDL
    assert "PARTITION BY toYYYYMM(answered_at)" in DDL
    assert "TTL toDateTime(answered_at) + toIntervalDay(retention_days)" in DDL


def test_a_label_keeps_neither_the_citations_nor_the_audience_of_its_answer() -> None:
    _, label = _rows()
    assert (label["citations"], label["audience"]) == ([], "")
    assert (label["answered_at"], label["retention_days"]) == (RECORD.answered_at, 90)


def test_every_read_keeps_a_row_within_both_retention_bounds() -> None:
    sql = feedback_store._ANSWER_BY_RUN_SQL
    assert feedback_store.LIVE_ROWS_SQL in sql and "FINAL" in sql
    assert "toIntervalDay({retention:UInt16})" in feedback_store.LIVE_ROWS_SQL
    assert "toIntervalDay(retention_days) > now()" in feedback_store.LIVE_ROWS_SQL

"""The pure parts of answer feedback: who an answer's audience admits, the answer's hash,
a cited item's stored tuple, the run id an answer carries, the label a run counts and who
may read its notes."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from server.assistant.app.agent import State
from server.assistant.domain.feedback import (
    RUN_ID_PATTERN,
    CitedItem,
    LabelRow,
    answer_digest,
    audience_admits,
    effective_label,
    note_visible,
)

ROOT = Path(__file__).resolve().parents[2]
[MIGRATION] = (ROOT / "schemas/migrations").glob("*_answer_feedback.sql")
DDL = MIGRATION.read_text()


@pytest.mark.parametrize(
    ("audience", "held", "admits"),
    [
        ("", frozenset({"user:ada", "group:support"}), False),
        ("everyone", frozenset(), True),
        ("public", frozenset(), True),
        ("group:support", frozenset({"user:ada", "group:support"}), True),
        ("group:support", frozenset({"user:ada", "group:sales"}), False),
        ("user:ada", frozenset({"user:ada"}), True),
        ("user:ada", frozenset({"user:bo"}), False),
    ],
)
def test_an_audience_admits_only_a_caller_holding_it(
    audience: str, held: frozenset[str], admits: bool
) -> None:
    assert audience_admits(audience, held) is admits


def test_the_answer_digest_is_the_sha256_of_its_utf8_text() -> None:
    assert answer_digest("abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert answer_digest("é") != answer_digest("e")


def test_a_cited_items_tuple_follows_the_columns_field_order() -> None:
    block = re.search(r"`citations` Array\(Tuple\((.*?)\)\) DEFAULT", DDL, re.S)
    assert block, "the citations column is not an array of tuples"
    fields = [line.strip().split()[0] for line in block[1].split(",") if line.strip()]
    item = CitedItem("document", "support", "kb://acme/refunds.md", 4, 2, True, "d-1")
    assert fields == [
        "kind",
        "namespace",
        "item_key",
        "version",
        "chunk_idx",
        "verified",
        "doc_id",
    ]
    assert item.as_tuple() == ("document", "support", "kb://acme/refunds.md", 4, 2, 1, "d-1")
    assert CitedItem("memory", "support", "refunds/window", 3, -1, False).as_tuple()[-2:] == (
        0,
        "",
    )


def test_the_run_id_pattern_takes_an_answers_run_id_only() -> None:
    assert re.fullmatch(RUN_ID_PATTERN.strip("^$"), State().run_id)
    for other in ("assistant-x", "run:r1", "assistant-" + "0" * 31, "Assistant-" + "0" * 32):
        assert not re.fullmatch(RUN_ID_PATTERN.strip("^$"), other), other


AT = datetime(2026, 3, 1, 12, 0)


def _row(labeler_kind: str, label: str, *, minutes: int = 0, version: int = 1) -> LabelRow:
    """A label `minutes` after AT; each row its own labeler."""
    return LabelRow(
        kind="judge" if labeler_kind == "judge" else "label",
        labeler=f"{labeler_kind}-{minutes}-{version}",
        labeler_kind=labeler_kind,  # type: ignore[arg-type]
        label=label,
        note="",
        closed=False,
        version=version,
        recorded_at=AT + timedelta(minutes=minutes),
        fingerprint="",
    )


def test_a_persons_label_outranks_automation_and_the_judge() -> None:
    person = _row("person", "correct")
    rows = [_row("automation", "wrong", minutes=5), _row("judge", "wrong", minutes=9), person]
    assert effective_label(rows) == person


def test_of_two_persons_the_later_label_counts() -> None:
    later = _row("person", "wrong", minutes=3)
    assert effective_label([_row("person", "correct", minutes=1), later]) == later


def test_a_retracted_label_drops_its_person_and_automation_then_counts() -> None:
    automation = _row("automation", "partly_correct")
    rows = [_row("person", "retracted", minutes=4), automation, _row("judge", "wrong")]
    assert effective_label(rows) == automation


def test_every_label_retracted_or_none_counts_nothing() -> None:
    assert effective_label([_row("person", "retracted"), _row("automation", "retracted")]) is None
    assert effective_label([]) is None


def test_a_tie_on_the_time_breaks_on_the_version() -> None:
    newer = _row("person", "wrong", version=2)
    assert effective_label([_row("person", "correct", version=1), newer]) == newer
    assert effective_label([newer, _row("person", "correct", version=1)]) == newer


@pytest.mark.parametrize(
    ("admin", "reach", "visible"),
    [
        (True, {"support": True, "policies": True}, True),
        (True, {"support": True, "policies": False}, False),
        (True, {"support": True, "policies": None}, False),
        (True, {"support": True}, False),
        (False, {"support": True, "policies": True}, False),
    ],
)
def test_a_note_shows_only_to_an_admin_who_reads_every_namespace_read(
    admin: bool, reach: dict[str, bool | None], visible: bool
) -> None:
    assert (
        note_visible(admin_of_home=admin, reach=reach, namespaces_read=["support", "policies"])
        is visible
    )


def test_an_answer_that_read_nothing_shows_its_notes_to_an_admin() -> None:
    assert note_visible(admin_of_home=True, reach={}, namespaces_read=[])

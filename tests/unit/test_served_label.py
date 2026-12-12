"""server/memory/domain/served_label.py: the one label a printed memory line carries, its
served text, and the legend of a reply's labels."""

from __future__ import annotations

import re

from server.memory.domain import served_label

UNDECIDED = "(undecided)"
SAID = "(undecided, said=assistant)"


def test_labels() -> None:
    assert served_label.label("undecided", "assistant") == SAID
    assert served_label.label("undecided", "mixed") == UNDECIDED
    assert served_label.label("undecided", "") == UNDECIDED
    assert served_label.label("decided", "assistant") == ""
    assert served_label.label("", "") == ""
    assert served_label.lead(SAID) == SAID + " "
    assert served_label.lead("") == ""


def test_out_of_date_wins() -> None:
    label = served_label.label("undecided", "assistant", out_of_date="renamed in a1b2")
    assert label == "(out of date: renamed in a1b2)"
    assert served_label.legend([label]) == ""


def test_legend_has_no_bare_separator() -> None:
    for marker, sentence in served_label.LEGEND_PARTS:
        assert "; " not in sentence and not sentence.endswith(".")
        word = marker.strip("(").split("=")[0]
        assert word in sentence, marker


def test_writer_clause() -> None:
    assert served_label.WRITER_CLAUSE in served_label.legend([SAID], writer_shown=True)
    assert served_label.WRITER_CLAUSE not in served_label.legend([SAID])
    # no said part, no clause
    assert served_label.WRITER_CLAUSE not in served_label.legend([UNDECIDED], writer_shown=True)


def test_legend_golden() -> None:
    full = served_label.legend([SAID, UNDECIDED])
    assert full == (
        "undecided: put forward, never decided; said=assistant: said by the assistant, adopted "
        "by no user turn; lines marked undecided are not rules: ask the user before acting on "
        "one."
    )
    writer = served_label.legend([SAID], writer_shown=True)
    plain = served_label.legend([UNDECIDED])
    assert plain == (
        "undecided: put forward, never decided; lines marked undecided are not rules: ask the "
        "user before acting on one."
    )
    assert (len(writer), len(full), len(plain)) == (226, 175, 111)
    assert served_label.legend(["", ""]) == ""


def test_text_drops_hedge_when_decided() -> None:
    value = (
        "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later"
    )
    assert served_label.text(value, "decided") == "Move CI caching to a Redis sidecar"


def test_text_keeps_hedge_when_undecided() -> None:
    value = "Move CI caching to a Redis sidecar — floated by the assistant"
    assert served_label.text(value, "undecided", "preference") == value


def test_text_drops_proposed_verb() -> None:
    statement = "Pick a store. Proposed postgres because it is there."
    assert served_label.text(statement, "undecided", "decision") == (
        "Pick a store. Postgres because it is there."
    )
    assert served_label.text(statement, "undecided", "preference") == statement


def test_text_leaves_unstaged_rows() -> None:
    value = "notes — floated by the assistant"
    assert served_label.text(value, "") == value


def test_undecided_line_one_parenthetical() -> None:
    value = (
        "Move CI caching to a Redis sidecar — floated by the assistant; the user said maybe later"
    )
    line = served_label.lead(SAID) + served_label.text(value, "undecided", "decision")
    assert len(re.findall(r"\(", line)) == 1


def test_legend_once() -> None:
    full = served_label.legend([SAID])
    plain = served_label.legend([UNDECIDED])
    memories = f"{full}\n- a line"
    decisions = f"{plain}\n- another line."
    later = "the build passes; it ends in a period."
    assert served_label.legend_once([memories, decisions, later]) == [
        memories,
        "- another line.",
        later,
    ]
    # a later legend keeps only the parts no earlier one printed
    first, second = served_label.legend_once([plain, full])
    assert first == plain
    assert second == "said=assistant: said by the assistant, adopted by no user turn."


def test_text_serves_json_excerpts() -> None:
    import json

    # memory.set stores a string as JSON text; a search excerpt adds the key after it
    hedged = json.dumps("Pin exact versions — floated by the assistant") + " (#pin)"
    assert served_label.text(hedged, "decided") == '"Pin exact versions" (#pin)'
    assert served_label.text(hedged, "undecided", "preference") == hedged
    proposed = json.dumps("Proposed postgres because it is there.") + " (#store)"
    assert served_label.text(proposed, "undecided", "decision") == (
        '"Postgres because it is there." (#store)'
    )

"""A coding client's own words of its recall read back as closed words and counts, or as
nothing: a reader of a stored label never meets another value."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import turn_labels


def test_silent_counts_keep_the_named_reasons_and_leave_out_the_rest() -> None:
    kept = {"same_topic": 9, "limit": 1, "most": 100_000}
    left_out: dict[Any, Any] = {
        "Same": 1,
        "a-b": 1,
        "": 1,
        "x" * 33: 1,
        "zero": 0,
        "over": 100_001,
        "flag": True,
        "text": "3",
        "share": 1.5,
        7: 1,
    }
    assert turn_labels.silent_counts({"v": 1, "silent": {**left_out, **kept}}) == kept


def test_silent_counts_keep_at_most_sixteen_reasons() -> None:
    reasons = {"r" + "_" * n: n for n in range(1, 30)}
    counts = turn_labels.silent_counts({"silent": reasons})
    assert counts == dict(list(reasons.items())[:16])


def test_silent_counts_keep_the_first_sixteen_valid_reasons_in_the_order_sent() -> None:
    # sent ahead of the valid ones, so a cut made before the filter keeps fewer than 16
    left_out: dict[Any, Any] = {"Same": 1, "zero": 0, "over": 100_001, "flag": True, 7: 1}
    # reverse alphabetical, with counts out of order, so a result sorted by reason or by
    # count fails
    sent = [(f"{letter}_reason", 7 * i % 20 + 1) for i, letter in enumerate("tsrqponmlkjihgfedcba")]
    counts = turn_labels.silent_counts({"silent": {**left_out, **dict(sent)}})
    assert list(counts.items()) == sent[:16]


@pytest.mark.parametrize("gate", [None, [], "silent", {}, {"silent": None}, {"silent": [1]}])
def test_a_gate_with_no_counts_reads_as_none(gate: Any) -> None:
    assert turn_labels.silent_counts(gate) == {}


@pytest.mark.parametrize("value", [None, 1, True, ["on"], {"on": 1}, "ON", "on "])
def test_another_value_is_no_word(value: Any) -> None:
    assert turn_labels.mode_word(value) == turn_labels.arm_word(value) == ""


def test_every_word_reads_as_itself() -> None:
    assert [turn_labels.mode_word(w) for w in turn_labels.RECALL_MODES] == [
        "first",
        "topic",
        "on",
        "off",
    ]
    assert [turn_labels.arm_word(w) for w in turn_labels.RECALL_ARMS] == ["on", "holdout"]
    assert turn_labels.plugin_version_text("1.10.0-rc.1+abc") == "1.10.0-rc.1+abc"

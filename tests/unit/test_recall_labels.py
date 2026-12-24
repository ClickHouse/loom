"""What a hook may declare about its recall: a trigger of a closed list and one short line
of cause."""

from __future__ import annotations

import pytest

from server.core.recall_labels import CAUSE_CHARS, RECALL_TRIGGERS, cause_text, trigger_word


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("npm test", "npm test"),
        ("  git\tpush \r\n\x1b[31m ", "git push [31m"),
        ("a\u2028b\ud800c", "a b c"),
        ("x" * (CAUSE_CHARS + 1), "x" * 80),
        ("x" * 1024, "x" * 80),
        ("x" * 1025, ""),
        ("", ""),
        (None, ""),
        (["npm test"], ""),
    ],
)
def test_a_cause_is_one_clean_line_of_80(sent: object, kept: str) -> None:
    assert cause_text(sent) == kept


@pytest.mark.parametrize("word", ["agent_search", "unknown", "Prompt", "", None, 7, ["prompt"]])
def test_a_derived_word_cannot_be_declared(word: object) -> None:
    """A reader derives `agent_search` and `unknown` from a row with no trigger."""
    assert trigger_word(word) == ""
    assert [trigger_word(known) for known in RECALL_TRIGGERS] == list(RECALL_TRIGGERS)

"""The one reader of a `memory.set` answer the importers share: whether the write is
stored as a proposal, and the lines that name the keys that wait."""

from __future__ import annotations

import pytest

from server.cli._proposed import KEYS_NAMED, stored_as_proposal, waiting_lines
from server.memory.domain.review_policy import SET_ADVISORY

_ONE = (
    "1 write is stored as a proposal and is served after an admin accepts it "
    "(loom proposals list --namespace team):"
)


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        ({"status": "proposed"}, True),
        # a dry run answers the advisory alone
        ({"status": "", "advisories": [SET_ADVISORY]}, True),
        ({"status": "active", "advisories": ["sensitivity: labelled medium"]}, False),
        ({"status": "active", "advisories": [7, None]}, False),
        ({}, False),
        (None, False),
        ("proposed", False),
    ],
)
def test_a_proposal_is_read_from_the_status_or_the_advisory(answer: object, want: bool) -> None:
    """Fails when a write the server stored as a proposal reads as written, when the
    server's advisory is reworded past the prefix this reads, or when an answer that
    names no review reads as a proposal."""
    assert stored_as_proposal(answer) is want


def test_waiting_lines_name_twenty_keys_then_count_the_rest() -> None:
    """Fails when the waiting keys are not named under a header that says how to list
    them, when more than 20 print, when no key still prints a header, or when a key's
    escape character reaches the terminal."""
    assert waiting_lines([], "team") == []
    assert waiting_lines(["deploy_window"], "team") == [_ONE, "  deploy_window"]
    keys = [f"key-{i}" for i in range(23)]
    assert KEYS_NAMED == 20
    assert waiting_lines(keys, "team") == [
        "23 writes are stored as proposals and are served after an admin accepts them "
        "(loom proposals list --namespace team):",
        *[f"  {key}" for key in keys[:20]],
        "  and 3 more",
    ]
    assert waiting_lines(["a\x1b[2J\nb"], "team")[1] == "  a [2J b"

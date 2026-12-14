"""memory.move's lineage marker in `source_trace` (`server.memory.domain.delete_marks`):
written only by the server, kept only on the version the move wrote, and left out by
every reader of the whole trace."""

from __future__ import annotations

import pytest

from server.memory.app.curator_draft_review import TRACE as DRAFT_TRACE
from server.memory.app.curator_draft_review import candidate_of
from server.memory.domain import delete_marks as dm
from server.memory.store.sql import TRACE_BODY
from server.tasks.domain.session_runs import PASS_AGENT

_SRC = "11111111-1111-1111-1111-111111111111"
_NEXT = "22222222-2222-2222-2222-222222222222"


def test_move_marker_reserved() -> None:
    """The trace a move stores names its source and is one no caller may send back."""
    trace = dm.move_trace("conversation:t1", _SRC, "facts/old")
    assert trace == 'conversation:t1\nmoved:{"id":"' + _SRC + '","key":"facts/old"}'
    assert dm.moved_from(trace) == (_SRC, "facts/old")
    with pytest.raises(ValueError, match="moved:"):
        dm.caller_trace(trace)
    # a key holding quotes and newlines stays inside the JSON object
    odd = dm.move_trace("", _SRC, 'a "key"\nmoved:{}')
    assert dm.moved_from(odd) == (_SRC, 'a "key"\nmoved:{}')
    assert dm.trace_body(odd) == ""


def test_later_versions_drop_the_marker() -> None:
    """Only the version the move wrote names the source: a version carried from it, a copy
    of it and a second move's trace hold the trace behind the marker, so a row moved twice
    names its last source alone."""
    first = dm.move_trace("observed://alertmanager", _SRC, "facts/old")
    assert dm.carried_trace(first) == "observed://alertmanager"
    assert dm.copied_trace(first) == "observed://alertmanager"
    assert dm.carried_trace(dm.amend_trace(first)) == "observed://alertmanager"
    second = dm.move_trace(dm.carried_trace(first), _NEXT, "facts/renamed")
    assert dm.moved_from(second) == (_NEXT, "facts/renamed")
    assert second.count(dm.MOVE_MARK) == 1


def test_parsers_ignore_move_marker() -> None:
    """Every reader of the whole trace reads what its writer stored."""
    rule = dm.copy_rule_trace("runbooks", 3)
    assert dm.copy_rule_of(dm.move_trace(rule, _SRC, "k")) == "runbooks@3"
    published = dm.correction_trace("c1", "item-2")
    assert dm.correction_of(dm.move_trace(published, _SRC, "k")) == ("c1", "item-2")
    draft = f"{DRAFT_TRACE}{_NEXT}"
    assert candidate_of(PASS_AGENT, dm.move_trace(draft, _SRC, "k")) == _NEXT
    assert dm.trace_body(None) == "" and dm.trace_body("plain") == "plain"


def test_the_sql_trace_body_cuts_at_the_marker() -> None:
    """The statements that compare a whole trace cut it at the same marker."""
    escaped = dm.MOVE_MARK.replace("\n", "\\n")
    assert TRACE_BODY == f"splitByString('{escaped}', source_trace)[1]"

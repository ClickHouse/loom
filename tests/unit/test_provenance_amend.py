"""The `amend:` marker of a bounded correction: who may write it, which version keeps
it, how its trace is classed, and the two stamps memory.amend draws."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.memory.domain import delete_marks, provenance
from server.memory.domain.past_time import is_correction
from server.memory.store import rows


def test_class_is_read_through_the_prefix() -> None:
    """A correction written with a tool's trace keeps that trace's class."""
    for prefix, cls in provenance._TRACE_PREFIXES:
        trace = prefix + "x"
        assert provenance.class_from_trace(delete_marks.amend_trace(trace)) == cls
        assert provenance.class_from_trace(trace) == cls
    assert provenance.class_from_trace(delete_marks.amend_trace("")) == ""
    assert provenance.class_from_trace(delete_marks.amend_trace("a note")) == ""


def test_caller_may_not_store_the_marker() -> None:
    """A plain write that stored the prefix would read as a bounded correction."""
    with pytest.raises(ValueError, match="amend:"):
        delete_marks.caller_trace("amend:x")
    assert delete_marks.caller_trace("amended by hand") == "amended by hand"


def test_a_carried_trace_drops_the_marker() -> None:
    """A later version that carries a correction's trace is an ordinary row."""
    assert delete_marks.carried_trace("amend:x") == "x"
    assert delete_marks.carried_trace("amend:") == ""
    assert not is_correction(delete_marks.carried_trace("amend:conversation:t1"))
    assert delete_marks.copied_trace("amend:copy_rule:r@1") == ""
    assert delete_marks.carried_trace("conversation:t1") == "conversation:t1"


def test_the_marker_is_the_one_the_past_time_rule_reads() -> None:
    assert delete_marks.is_amend(delete_marks.amend_trace("x"))
    assert is_correction(delete_marks.amend_trace(""))
    assert not delete_marks.is_amend("x")
    assert not delete_marks.is_amend(None)


@pytest.mark.parametrize("last", [997, 998, 999])
def test_amend_versions_share_a_microsecond(monkeypatch: pytest.MonkeyPatch, last: int) -> None:
    """Two stamps in different microseconds leave a record time that holds the
    correction without the head's copy above it."""
    drawn = 1_796_799_168_003_525_000 + last
    monkeypatch.setattr(rows, "next_version", lambda: drawn)
    correction, head = rows.amend_versions(SimpleNamespace(version=drawn - 5_000))
    assert head == correction + 2
    assert correction // 1000 == head // 1000
    assert correction >= drawn


def test_amend_versions_outrank_a_head_stamped_ahead(monkeypatch: pytest.MonkeyPatch) -> None:
    """Over a head whose writer's clock runs ahead, both stamps still sit above it."""
    monkeypatch.setattr(rows, "next_version", lambda: 1_000_000)
    ahead = 5_000_000_998
    correction, head = rows.amend_versions(SimpleNamespace(version=ahead))
    assert ahead < correction < head == correction + 2
    assert correction // 1000 == head // 1000

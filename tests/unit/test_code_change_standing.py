"""Which code marks of a memory are cleared once somebody said it is still true
(`server.memory.domain.code_change.standing`, `clear_times`)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.memory.domain import code_change
from server.memory.domain.code_change import NO_MARK, clear_times, standing
from server.memory.store.code_links import LINK_COLS

_AT = datetime(2026, 9, 11, 12, 0, 0)
_SECOND = timedelta(seconds=1)
_COMMIT = "a" * 40
_SHA = "b" * 64


def _link(state: str = "changed", **over: Any) -> dict[str, Any]:
    marked = state in code_change.STALE
    return LINK_COLS | {
        "path": "src/a.py",
        "qualified_name": "a::f",
        "state": state,
        "changed_since": _COMMIT if marked else "",
        "changed_at": _AT if marked else NO_MARK,
        "checked_at": _AT + timedelta(days=1),
        **over,
    }


def _callee(name: str, at: datetime) -> dict[str, Any]:
    return {"path": "src/b.py", "name": name, "commit": _COMMIT, "at": at}


@pytest.mark.parametrize("state", code_change.STALE)
@pytest.mark.parametrize(
    ("said", "cleared"),
    [(None, False), (_AT - _SECOND, False), (_AT, True), (_AT + _SECOND, True)],
    ids=["never", "before", "same-second", "after"],
)
def test_a_mark_no_newer_than_the_last_confirmation_is_cleared(
    state: str, said: datetime | None, cleared: bool
) -> None:
    stored = _link(state)
    for times in ((said, None), (None, said), (said, _AT - timedelta(days=9))):
        (link,) = standing([stored], *times)
        assert link["confirmed"] is code_change.confirmed(link) is cleared
        assert link["state"] == ("fresh" if cleared else state)
        assert link["changed_since"] == ("" if cleared else _COMMIT)
        # clearing a mark finds no code
        assert code_change.located(link) is (state == "changed")
    assert stored == _link(state)


def test_a_mark_whose_time_is_not_stored_reads_as_made_at_the_last_check() -> None:
    stored = _link(changed_at=NO_MARK)
    assert standing([stored], stored["checked_at"] - _SECOND, None)[0]["state"] == "changed"
    assert standing([stored], stored["checked_at"], None)[0]["state"] == "fresh"


def test_links_keep_their_order_and_only_stale_ones_are_confirmed() -> None:
    links = [_link(s) for s in ("moved", "missing", "pending", "fresh")]
    links.append(_link("unresolved", changed_at=_AT + _SECOND))
    out = standing(links, _AT, None)
    assert [a["state"] for a in out] == ["moved", "fresh", "pending", "fresh", "unresolved"]
    assert [a["confirmed"] for a in out] == [False, True, False, False, False]
    assert code_change.worst_commit(out) == _COMMIT


def test_a_changed_callee_is_dropped_by_its_own_time() -> None:
    old, new = _callee("old", _AT), _callee("new", _AT + _SECOND)
    link = _link("fresh", deps_changed=[new, old], deps_more=3)
    (untouched,) = standing([link], _AT - _SECOND, None)
    assert (untouched["deps_changed"], untouched["deps_more"]) == ([new, old], 3)
    (partly,) = standing([link], None, _AT)
    assert (partly["deps_changed"], partly["deps_more"]) == ([new], 0)


def test_an_attestation_clears_only_while_it_binds_the_text() -> None:
    head = {
        "sha": _SHA,
        "verified_by": "human:alice",
        "verified_sha256": _SHA,
        "verified_at": _AT,
        "confirmed_at": None,
    }
    assert clear_times(head) == (None, _AT)
    assert clear_times(head | {"sha": "c" * 64, "confirmed_at": _AT}) == (_AT, None)
    assert clear_times(head | {"verified_by": ""}) == (None, None)
    # a read's row names its hash `content_sha256`, which ClickHouse may return as bytes
    row = {k: v for k, v in head.items() if k != "sha"} | {"content_sha256": _SHA.encode()}
    assert clear_times(row) == (None, _AT)

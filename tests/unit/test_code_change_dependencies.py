"""What a read says of the changed code that a memory's linked code relies on
(`server.memory.domain.code_change.dependencies`, `dependency_note`), and which lessons of
a code answer say it."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app.symbol.symbol import _member_lessons
from server.memory.domain import code_change
from server.memory.domain.code_change import (
    dependencies,
    dependency_fields,
    dependency_note,
    standing,
)
from server.memory.store.code_links import LINK_COLS

_AT = datetime(2026, 9, 11, 12, 0, 0)


def _mark(name: str, minutes: int = 0, *, path: str = "x.py", commit: str = "1") -> dict[str, Any]:
    at = _AT + timedelta(minutes=minutes)
    return {"path": path, "name": f"x::{name}", "commit": commit * 40, "at": at}


def _link(*marks: dict[str, Any], more: int = 0, **over: Any) -> dict[str, Any]:
    return LINK_COLS | {"deps_changed": list(marks), "deps_more": more, "changed_at": _AT} | over


def _names(links: list[dict[str, Any]]) -> tuple[list[str], int]:
    changes, more = dependencies(links)
    return [c.symbol.removeprefix("x::") for c in changes], more


def test_one_changed_dependency_reads_as_one_sentence() -> None:
    mark = {
        "path": "billing/rules.py",
        "name": "billing.rules::apply_pricing_rules",
        "commit": "9b5c03f" + "0" * 33,
        "at": _AT,
    }
    changes, more = dependencies([_link(mark)])
    assert [c.model_dump() for c in changes] == [
        {"path": mark["path"], "symbol": mark["name"], "changed_since": mark["commit"]}
    ]
    assert dependency_note(changes, more) == (
        "Code it relies on changed: `apply_pricing_rules` in `billing/rules.py`, commit "
        "9b5c03f. Read it before you rely on this note."
    )


def test_several_are_named_with_their_commits_and_the_rest_counted() -> None:
    links = [_link(_mark("a", 1), _mark("A::b", path="y\n`z.py", commit="2"), more=3)]
    assert dependency_note(*dependencies(links)) == (
        "Code it relies on changed: `a` in `x.py`, commit 1111111; `x.A.b` in `y 'z.py`, "
        "commit 2222222; and 3 more. Read them before you rely on this note."
    )
    assert dependency_note(*dependencies([_link(_mark("a"), more=1)])).endswith(
        "Read them before you rely on this note."
    )
    assert dependency_note([], 0) == ""


@pytest.mark.parametrize("state", code_change.STALE)
def test_a_stale_link_leaves_the_dependencies_out_until_it_is_confirmed(state: str) -> None:
    links = [_link(_mark("a", 1)), _link(state=state)]
    assert _names(links) == ([], 0)
    # somebody said that the memory is still true, and the dependency changed after that
    assert _names(standing(links, _AT, None)) == (["a"], 0)


def test_the_newest_are_named_once_over_the_links_and_the_rest_counted() -> None:
    first = _link(*(_mark(n, i) for i, n in enumerate("abcd")), more=2)
    second = _link(_mark("b", 9, commit="2"), _mark("e", 5), _mark("f", -1), state="moved")
    assert _names([first, second]) == (["b", "e", "d", "c", "a"], 3)
    assert dependencies([first, second])[0][0].changed_since == "2" * 40


def _lesson(*names: str, more: int = 0, state: str = "fresh", key: str = "k") -> dict[str, Any]:
    fields = dependency_fields(*dependencies([_link(*map(_mark, names), more=more)]))
    return {"namespace": "n", "memory_key": key, "code_state": state} | fields


def test_a_lesson_of_several_members_names_what_each_relies_on() -> None:
    groups = [[_lesson("a", more=1)], [_lesson("a", "b")], [_lesson()], [_lesson(key="other")]]
    joined, other = _member_lessons(["m1", "m2", "m3", "m4"], groups, [])
    assert joined["linked_symbols"] == ["m1", "m2", "m3"]
    assert joined == _lesson("a", "b", more=1) | {"linked_symbols": ["m1", "m2", "m3"]}
    assert other == _lesson(key="other") | {"linked_symbols": ["m4"]}


def test_a_changed_function_that_several_members_call_counts_once() -> None:
    groups = [[_lesson(*"abcde")], [_lesson("f")], [_lesson("f")]]
    (joined,) = _member_lessons(["m1", "m2", "m3"], groups, [])
    assert [c["symbol"] for c in joined["dependencies_changed"]] == [f"x::{n}" for n in "abcde"]
    assert joined["dependencies_changed_more"] == 1
    assert "; and 1 more. " in joined["dependencies_note"]


def test_a_member_that_changed_itself_leaves_the_others_dependencies_out() -> None:
    groups = [[_lesson("a")], [_lesson(state="changed")]]
    fresh, changed = _member_lessons(["m1", "m2"], groups, [])
    assert fresh == _lesson() | {"linked_symbols": ["m1"]}
    assert changed == _lesson(state="changed") | {"linked_symbols": ["m2"]}

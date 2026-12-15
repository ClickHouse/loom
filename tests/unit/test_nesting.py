"""`server.core.nesting`: how deep a value nests, and a copy cut at a level."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import BaseModel, PrivateAttr

from server.core.nesting import MAX_NESTING, cut_copy, nests_past


def _arrays(depth: int, leaf: Any = "leaf") -> Any:
    value = leaf
    for _ in range(depth):
        value = [value]
    return value


def _objects(depth: int, leaf: Any = "leaf") -> Any:
    value = leaf
    for _ in range(depth):
        value = {"a": value}
    return value


def _mixed(depth: int) -> Any:
    value: Any = "leaf"
    for level in range(depth):
        value = [1, value] if level % 2 else {"a": "text", "b": value}
    return value


def _depth(value: Any) -> int:
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, dict | list):
            deepest = max(deepest, level)
            stack.extend(
                (m, level + 1) for m in (node if isinstance(node, list) else node.values())
            )
    return deepest


class _Inner(BaseModel):
    value: Any = None
    label: str = ""


class _Answer(BaseModel):
    found: bool = False
    value: Any = None
    rows: list[_Inner] = []
    _note: str = PrivateAttr(default="")


@pytest.mark.parametrize("build", [_arrays, _objects, _mixed], ids=["arrays", "objects", "mixed"])
def test_a_value_nests_past_the_bound_one_level_above_it(build: Any) -> None:
    """Fails when the count is off by one: a container is level 1, so a value of
    `MAX_NESTING` levels is within the bound and one more is past it."""
    assert not nests_past(build(MAX_NESTING), MAX_NESTING)
    assert nests_past(build(MAX_NESTING + 1), MAX_NESTING)


@pytest.mark.parametrize("scalar", ["text", "[" * 500, 7, 1.5, True, None])
def test_a_scalar_nests_nowhere(scalar: Any) -> None:
    """Fails when a scalar counts as a level: a string of brackets is a string."""
    assert not nests_past(scalar, 0)
    assert nests_past([], 0) and nests_past({}, 0) and not nests_past([], 1)


def test_the_deepest_branch_decides() -> None:
    """Fails when only the first or the last member is walked."""
    wide = [1, "a", {"x": 1}, _arrays(5), {"y": _objects(7)}, [], None]
    assert not nests_past(wide, 9)
    assert nests_past(wide, 8)


def test_a_value_nested_as_deep_as_the_parser_reads_is_walked() -> None:
    """Fails when a walk does not read a value of the depth the body parser reads."""
    assert nests_past(_arrays(9_000), MAX_NESTING)
    assert nests_past(_objects(9_000), MAX_NESTING)
    assert not nests_past(_arrays(9_000), 9_000)
    kept, cut = cut_copy(_Answer(value=_mixed(9_000)), 20)
    assert cut == 1 and _depth(kept.value) == 19


def test_a_model_is_a_level_and_its_fields_are_walked() -> None:
    """Fails when a wire model hides what it holds: the model is level 1, a field's
    container level 2."""
    answer = _Answer(rows=[_Inner(value=_arrays(3))])
    # answer 1, rows 2, the row 3, its value 4 to 6
    assert not nests_past(answer, 6)
    assert nests_past(answer, 5)


def test_a_cut_copy_holds_null_below_the_level_and_counts_what_it_cut() -> None:
    """Fails when the copy keeps a container below the level, drops one above it, or
    counts the levels under a cut container."""
    value = {"keep": [1, [2]], "deep": _arrays(6), "also": {"a": {"b": {"c": [1]}}}, "n": 3}
    kept, cut = cut_copy(value, 3)
    assert kept == {
        "keep": [1, [2]],
        "deep": [[None]],
        "also": {"a": {"b": None}},
        "n": 3,
    }
    assert cut == 2 and _depth(kept) == 3
    assert cut_copy(value, 50) == (value, 0)
    assert cut_copy("text", 0) == ("text", 0) and cut_copy([1], 0) == (None, 1)


def test_a_cut_copy_leaves_its_input_as_it_was() -> None:
    """Fails when the cut is made in place: the handler's result, and every container
    it holds, is what it was."""
    inner = _Inner(value=_arrays(8), label="x")
    answer = _Answer(found=True, value=_objects(9), rows=[inner])
    before = copy.deepcopy(answer)
    kept, cut = cut_copy(answer, 4)
    assert cut == 2
    assert answer == before and answer.rows[0] is inner and inner.value == _arrays(8)
    assert kept is not answer and kept.rows is not answer.rows and kept.rows[0] is not inner
    assert kept.value == {"a": {"a": {"a": None}}}
    assert kept.rows[0].value == [None] and kept.rows[0].label == "x"


def test_a_cut_copy_of_a_model_keeps_its_fields_set_and_private_attributes() -> None:
    """Fails when the copy is built from the model's fields: a serializer that leaves
    out the fields a handler did not set reads `model_fields_set`."""
    answer = _Answer(value=_arrays(9))
    answer._note = "kept"
    kept, cut = cut_copy(answer, 3)
    assert cut == 1 and kept.value == [[None]]
    assert kept.model_fields_set == {"value"} == answer.model_fields_set
    assert kept._note == "kept"
    assert kept.model_dump(exclude_unset=True) == {"value": [[None]]}

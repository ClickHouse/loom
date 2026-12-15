"""How deep a JSON value nests, and a copy of one cut at a level.

An array or an object is one level, what it holds is one level deeper, and a scalar is
level 0. Both walks keep their own stack, so they read a value of any depth without
recursion. They descend a `dict`, a `list` and a wire model (its instance dict): nothing
else holds a parsed value.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

# The most arrays and objects an argument, or a restored value, nests inside one another.
# not a setting: a higher bound stores what no answer carries, a lower one refuses stored values
MAX_NESTING = 100

# Tested first, so a string or a number is passed over in one check.
_SCALARS = (str, int, float, type(None))
_CONTAINERS = (dict, list, BaseModel)


def _nests(value: Any) -> bool:
    return not isinstance(value, _SCALARS) and isinstance(value, _CONTAINERS)


def _slots(node: Any) -> Any:
    """The `dict` or `list` that holds a container's members."""
    return node.__dict__ if isinstance(node, BaseModel) else node


def nests_past(value: Any, limit: int) -> bool:
    """Whether `value` nests arrays and objects more than `limit` deep."""
    if not _nests(value):
        return False
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, level = stack.pop()
        if level > limit:
            return True
        slots = _slots(node)
        for member in slots if isinstance(slots, list) else slots.values():
            if _nests(member):
                stack.append((member, level + 1))
    return False


def _shallow(node: Any) -> Any:
    if isinstance(node, BaseModel):
        return node.model_copy()  # keeps `model_fields_set` and the private attributes
    return list(node) if isinstance(node, list) else dict(node)


def cut_copy(value: Any, limit: int) -> tuple[Any, int]:
    """A copy of `value` in which every array and object below level `limit` is None, and
    how many became None. Each container the copy keeps is its own, so `value` and what it
    holds are not changed."""
    if not _nests(value):
        return value, 0
    if limit < 1:
        return None, 1
    root = _shallow(value)
    cut = 0
    stack: list[tuple[Any, int]] = [(root, 1)]
    while stack:
        node, level = stack.pop()
        slots = _slots(node)
        members = enumerate(slots) if isinstance(slots, list) else slots.items()
        for at, member in list(members):
            if not _nests(member):
                continue
            if level >= limit:
                slots[at] = None
                cut += 1
            else:
                slots[at] = kept = _shallow(member)
                stack.append((kept, level + 1))
    return root, cut

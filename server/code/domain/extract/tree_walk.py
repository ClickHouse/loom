"""Depth-first walks for syntax trees that can exceed the interpreter's stack."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


def named_descendants(root: Any, *, stop_at: str = "") -> Iterator[Any]:
    """Visit named children in source order. Yield a stop node without entering it."""
    pending = list(reversed(root.named_children))
    while pending:
        node = pending.pop()
        yield node
        if node.type != stop_at:
            pending.extend(reversed(node.named_children))

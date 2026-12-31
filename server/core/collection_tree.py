"""The walk up an org's collection tree, shared by the access gate (`sharing.Tree`) and the
lapse rule of label removals (`label_scope.target_grants`), so a collection inherits the
same ancestors in both."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

# Ancestors a collection inherits from, at most; `collection.move` refuses a deeper tree.
# not a setting: a lower value would cut inheritance in trees already stored
MAX_DEPTH: Final = 8


def lineage(parent: Mapping[str, str], namespace: str) -> list[str]:
    """`namespace` and its ancestors under `parent` (each collection's parent, '' for a
    root), nearest first, at most `MAX_DEPTH` of them. A cycle stops the walk where it
    repeats."""
    out = [namespace]
    node = parent.get(namespace, "")
    while node and node not in out and len(out) <= MAX_DEPTH:
        out.append(node)
        node = parent.get(node, "")
    return out

"""The `include_per_item` entry an answer's `applied` carries, for a case that checks what a
read served and left out of per-item content."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def per_item_entry(answer: Mapping[str, Any]) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or () if e.get("field") == "include_per_item"]
    assert len(found) <= 1, found
    return dict(found[0]) if found else None

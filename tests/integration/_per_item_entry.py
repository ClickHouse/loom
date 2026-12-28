"""The `include_per_item` entry an answer's `applied` carries, for a case that checks what a
read served and left out of per-item content. An HTTP reply sends the entry's unset values
as null and an MCP reply leaves them out, so a case that reads both compares each entry
without them (`unset_dropped`, `without_unset`). An answer that carries no entry can still
count what it left out in a `withheld` map (`withheld_count`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def per_item_entry(
    answer: Mapping[str, Any], *, unset_dropped: bool = False
) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or () if e.get("field") == "include_per_item"]
    assert len(found) <= 1, found
    if not found:
        return None
    return without_unset(found[0]) if unset_dropped else dict(found[0])


def without_unset(entry: Mapping[str, Any]) -> dict[str, Any]:
    """`entry` less its unset values, as an MCP reply sends it."""
    return {k: v for k, v in entry.items() if v is not None}


def withheld_count(value: Any) -> int:
    """Every count a `withheld` map of `value` holds, at any depth."""
    if isinstance(value, dict):
        own = value.get("withheld")
        counted = sum(n for n in own.values() if isinstance(n, int)) if isinstance(own, dict) else 0
        return counted + sum(withheld_count(v) for k, v in value.items() if k != "withheld")
    if isinstance(value, list):
        return sum(withheld_count(v) for v in value)
    return 0

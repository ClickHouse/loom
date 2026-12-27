"""The `include_per_item` entry of a reply's `applied`, as the per-item read cases compare
it. An HTTP reply sends the entry's unset values as null and an MCP reply leaves them out,
so a case that reads both compares each entry without them (`unset_dropped`)."""

from __future__ import annotations

from typing import Any


def per_item_entry(answer: dict[str, Any], *, unset_dropped: bool = False) -> dict[str, Any] | None:
    """The answer's `include_per_item` entry of `applied`; None when it has none."""
    found = [e for e in answer.get("applied") or [] if e["field"] == "include_per_item"]
    assert len(found) <= 1, found
    return _kept(found[0], unset_dropped) if found else None


def left_out_entry(
    requested: Any, items: str, rows: str, left_out: int, *, unset_dropped: bool = False
) -> dict[str, Any]:
    """The entry of a read sent `requested` that served `items` and `rows` and left out
    `left_out` documents."""
    entry = {
        "field": "include_per_item",
        "requested": requested,
        "served": {"items": items, "rows": rows},
        "setting": None,
        "reason": "left_out",
        "left_out": left_out,
    }
    return _kept(entry, unset_dropped)


def _kept(entry: dict[str, Any], unset_dropped: bool) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if v is not None} if unset_dropped else entry

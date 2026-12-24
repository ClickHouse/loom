"""The information-flow label of an MCP tool result (`_meta.ifc`, `ifc.result_label`):
the label of each document hit or fetched document the reply serves, in reply order, and
how many other items it serves with no label (memories, private notes, conversation,
profile, tracker and live items).

Each item's label is read from the full answer, before lean rendering left the per-item
labels out, and the items are those of the reply as sent, so a hit a reply budget cut is
not listed. `_meta` is no model text: the reply budget measures `content` and
`structuredContent` alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.ifc import UNKNOWN, ResultItemLabel, result_label

# The `search.query` section whose hits carry a label.
_LABELLED_SECTION = "knowledge"
# The lists of items a section serves: its hits, the memory section's private notes and
# the live section's rows of live sources' operations.
_ITEM_LISTS = ("results", "private_results", "op_results")
# The label of an item that carries none, as an answer a build that does not label
# stored: unknown, never a default audience.
_UNLABELLED = {"source_class": UNKNOWN, "audience_label": UNKNOWN, "machine_authored": False}


def _results(section: Any) -> list[Any]:
    """The `results` list of `section`; [] for a value that is no section, such as the
    lists and strings a `search.query` answer holds beside its sections."""
    return (section.get("results") or []) if isinstance(section, Mapping) else []


def _served_count(section: Any) -> int:
    """How many items `section` serves, over each of its item lists; 0 for a value that is
    no section."""
    if not isinstance(section, Mapping):
        return 0
    return sum(len(section.get(key) or []) for key in _ITEM_LISTS)


def _item(full: Mapping[str, Any], ref: str) -> ResultItemLabel:
    """The label `full`, a dumped hit or found fetched document, carries in its `_meta`."""
    label = (full.get("_meta") or {"ifc": _UNLABELLED})["ifc"]
    return ResultItemLabel(
        ref=ref,
        namespace=str(full.get("namespace") or ""),
        source_class=label["source_class"],
        audience_label=label["audience_label"],
        machine_authored=label["machine_authored"],
    )


def _hit_items(full: list[Any], served: list[Any]) -> list[ResultItemLabel]:
    """The label of each hit of `served`, the reply's hits, from the hit of `full` with
    the same ref, in reply order; a hit that names no ref is listed from the reply's copy,
    which holds no `_meta`, as `unknown`: the label never fails the reply."""
    by_ref = {h["ref"]: h for h in full if "ref" in h}
    return [_item(by_ref.get(h.get("ref")) or h, str(h.get("ref") or "")) for h in served]


def _fetch_items(full: list[Any], served: list[Any]) -> list[ResultItemLabel]:
    """The label of each found item of `served`, the reply's items of a read of several
    documents, from the item of `full` at the same place, in reply order. A missing or
    deferred item serves no document and carries no label."""
    return [_fetched(item) for item in full[: len(served)] if item.get("found")]


def _fetched(full: Mapping[str, Any]) -> ResultItemLabel:
    """The label of `full`, a found fetched document, under its address."""
    return _item(full, str(full.get("source_uri") or ""))


def search_meta(full: Mapping[str, Any], served: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `_meta` of a `loom_search` result: the label of its knowledge hits, every other
    section's items counted unlabelled; None when the answer holds no knowledge hit."""
    hits = _results(full.get(_LABELLED_SECTION))
    if not hits:
        return None
    items = _hit_items(hits, _results(served.get(_LABELLED_SECTION)))
    unlabelled = sum(_served_count(v) for k, v in served.items() if k != _LABELLED_SECTION)
    return {"ifc": result_label(items, unlabelled)}


def op_meta(op_name: str, full: Any, served: Any) -> dict[str, Any] | None:
    """The `_meta` of a `knowledge.search` or `knowledge.get` tool result, the items of a
    search's `live` section counted unlabelled; None for another op and for an answer with
    no document."""
    if op_name == "knowledge.search" and _results(full):
        hits = _hit_items(_results(full), _results(served))
        return {"ifc": result_label(hits, _served_count(served.get("live")))}
    if op_name != "knowledge.get" or not full.get("found"):
        return None
    if "items" not in full:
        return {"ifc": result_label([_fetched(full)], 0)}
    items = _fetch_items(full["items"], served.get("items") or [])
    return {"ifc": result_label(items, 0)} if items else None


__all__ = ["op_meta", "search_meta"]

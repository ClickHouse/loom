"""The information-flow label of an MCP tool result (`_meta.ifc`, `ifc.result_label`):
the label of each document hit or fetched document the reply serves, in reply order, and
how many other items it serves with no label (memory, conversation, profile, tracker and
live items).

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
# The label of an item that carries none, as an answer a build that does not label
# stored: unknown, never a default audience.
_UNLABELLED = {"source_class": UNKNOWN, "audience_label": UNKNOWN, "machine_authored": False}


def _results(section: Any) -> list[Any]:
    """The `results` list of `section`; [] for a value that is no section, such as the
    lists and strings a `search.query` answer holds beside its sections."""
    return (section.get("results") or []) if isinstance(section, Mapping) else []


def _item(full: Mapping[str, Any], ref: str) -> ResultItemLabel:
    """The label `full`, a dumped hit or found fetch answer, carries in its `_meta`."""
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
    the same ref, in reply order."""
    by_ref = {h["ref"]: h for h in full}
    return [_item(by_ref[h["ref"]], h["ref"]) for h in served]


def search_meta(full: Mapping[str, Any], served: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `_meta` of a `loom_search` result: the label of its knowledge hits, every other
    section's items counted unlabelled; None when the answer holds no knowledge hit."""
    hits = _results(full.get(_LABELLED_SECTION))
    if not hits:
        return None
    items = _hit_items(hits, _results(served.get(_LABELLED_SECTION)))
    unlabelled = sum(len(_results(v)) for k, v in served.items() if k != _LABELLED_SECTION)
    return {"ifc": result_label(items, unlabelled)}


def op_meta(op_name: str, full: Any, served: Any) -> dict[str, Any] | None:
    """The `_meta` of a `knowledge.search` or `knowledge.get` tool result, the hits of a
    search's `live` section counted unlabelled; None for another op, for an answer with
    no document and for a read of several (`items`), whose items carry no label."""
    if op_name == "knowledge.search" and _results(full):
        hits = _hit_items(_results(full), _results(served))
        return {"ifc": result_label(hits, len(_results(served.get("live"))))}
    if op_name == "knowledge.get" and full.get("found") and "items" not in full:
        return {"ifc": result_label([_item(full, full["source_uri"])], 0)}
    return None


__all__ = ["op_meta", "search_meta"]

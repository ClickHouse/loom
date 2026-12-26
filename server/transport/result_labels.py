"""The information-flow label of an MCP tool result (`_meta.ifc`, `ifc.result_label`):
the label of each hit or fetched document the reply serves, in reply order, and how many
other items it serves with no label (live sources' operation rows and hits an older build
served without one).

Each item's label is read from the full answer, before lean rendering left the per-item
labels out or stated a shared one on its section, and the items are those of the reply
as sent, so a hit a reply budget cut is not listed: the lean pass keeps a section's hits
one for one and in order, and a cut keeps a prefix of each list. A served hit that names
another ref than the answer's hit at its place is counted unlabelled, never given that
hit's label. `_meta` is no model text: the reply budget measures `content` and
`structuredContent` alone.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.ifc import UNKNOWN, ResultItemLabel, result_label
from server.transport.lean_results import LABELLED_HIT_LISTS, LABELLED_SECTIONS

# The `search.query` section whose hits are documents, each labelled in its `_meta`.
_DOCUMENT_SECTION = "knowledge"
# The `search.query` sections that serve items. The answer's other keys, such as its
# facet counts, which a field name can key under a list's name, serve none.
_SECTIONS = frozenset({_DOCUMENT_SECTION, *LABELLED_SECTIONS})
# The list of items a section serves that carry no label: the live section's rows of
# live sources' operations.
_UNLABELLED_LIST = "op_results"
# The label of a document that carries none, as in an answer stored by a build that does
# not label documents: unknown, never a default audience.
_UNLABELLED = {"source_class": UNKNOWN, "audience_label": UNKNOWN, "machine_authored": False}
# The fields that name a hit, the first one it holds: a document's or a turn's ref, a
# memory's key, an issue's or a live item's link, a profile section's label. An issue
# with no link (a duplicate check's nearest) is named `<namespace>#<number>`, or
# `#<number>` when its namespace is not known.
_REF_FIELDS = ("ref", "memory_key", "url", "label")
# The fields that say who spoke a hit's text, a turn's `said` and a memory's `said_by`,
# and the values that name an agent among its speakers.
_SPEAKER_FIELDS = ("said", "said_by")
_AGENT_SPOKE = frozenset({"assistant", "mixed"})


def _list(section: Any, key: str) -> list[dict[str, Any]]:
    """The `key` list of `section`; [] for a section that holds none, or for no section
    (one the answer does not hold)."""
    return (section.get(key) or []) if isinstance(section, Mapping) else []


def _label(full: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The label `full`, a dumped hit or found fetched document, carries: a document's in
    its `_meta`, any other hit's in its own fields; None for one that carries none."""
    if meta := full.get("_meta"):
        label: Mapping[str, Any] = meta["ifc"]
        return label
    return full if full.get("audience_label") else None


def _item(full: Mapping[str, Any], ref: str, label: Mapping[str, Any]) -> ResultItemLabel:
    """`full`'s `label` under `ref`. A turn the assistant said, or a memory drawn from one,
    is machine-authored."""
    agent_spoke = any(full.get(f) in _AGENT_SPOKE for f in _SPEAKER_FIELDS)
    return ResultItemLabel(
        ref=ref,
        namespace=str(full.get("namespace") or ""),
        source_class=str(label.get("source_class") or UNKNOWN),
        audience_label=str(label["audience_label"]),
        machine_authored=bool(label.get("machine_authored")) or agent_spoke,
    )


def _ref(hit: Mapping[str, Any]) -> str:
    named = next((str(hit[f]) for f in _REF_FIELDS if hit.get(f)), "")
    if named or not hit.get("number"):
        return named
    return f"{hit.get('namespace') or ''}#{hit['number']}"


def _served_items(
    full: Any, served: Any, *, documents: bool = False
) -> tuple[list[ResultItemLabel], int]:
    """The label of each hit `served`, a lean section or answer, serves, read from the
    hit of `full` at its place, and how many items it serves with no label: each item of
    a list that carries none, a hit that carries none unless it is a document
    (`documents`), which is listed `unknown`, and a hit that names another ref than the
    hit of `full` at its place, whose label would be another hit's."""
    items: list[ResultItemLabel] = []
    unlabelled = len(_list(served, _UNLABELLED_LIST))
    for key in LABELLED_HIT_LISTS:
        for whole, sent in zip(_list(full, key), _list(served, key), strict=False):
            ref = _ref(whole)
            label = _label(whole) or (_UNLABELLED if documents else None)
            if label is None or _ref(sent) not in ("", ref):
                unlabelled += 1
            else:
                items.append(_item(whole, ref, label))
    return items, unlabelled


def _fetch_items(full: list[Any], served: list[Any]) -> list[ResultItemLabel]:
    """The label of each found item of `served`, the reply's items of a read of several
    documents, from the item of `full` at the same place, in reply order. A missing or
    deferred item serves no document and carries no label."""
    return [_fetched(item) for item in full[: len(served)] if item.get("found")]


def _fetched(full: Mapping[str, Any]) -> ResultItemLabel:
    """The label of `full`, a found fetched document, under its address."""
    return _item(full, str(full.get("source_uri") or ""), _label(full) or _UNLABELLED)


def _meta(items: list[ResultItemLabel], unlabelled: int) -> dict[str, Any] | None:
    return {"ifc": result_label(items, unlabelled)} if items or unlabelled else None


def search_meta(full: Mapping[str, Any], served: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `_meta` of a `loom_search` result: the label of every section's hits, in reply
    order; None when the reply serves no item."""
    items: list[ResultItemLabel] = []
    unlabelled = 0
    for name, section in served.items():
        if name not in _SECTIONS:
            continue
        found, missing = _served_items(full.get(name), section, documents=name == _DOCUMENT_SECTION)
        items += found
        unlabelled += missing
    return _meta(items, unlabelled)


def op_meta(op_name: str, full: Any, served: Any) -> dict[str, Any] | None:
    """The `_meta` of a `knowledge.search`, `memory.search` or `knowledge.get` tool
    result, a search's document hits then the hits of its `live` section; None for
    another op and for an answer with no hit or document."""
    if op_name == "knowledge.search":
        hits, unlabelled = _served_items(full, served, documents=True)
        live, missing = _served_items(full.get("live"), served.get("live"))
        return _meta([*hits, *live], unlabelled + missing)
    if op_name == "memory.search":
        return _meta(*_served_items(full, served))
    if op_name != "knowledge.get" or not full.get("found"):
        return None
    if "items" not in full:
        return {"ifc": result_label([_fetched(full)], 0)}
    items = _fetch_items(full["items"], served.get("items") or [])
    return {"ifc": result_label(items, 0)} if items else None


__all__ = ["op_meta", "search_meta"]

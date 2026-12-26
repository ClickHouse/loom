"""The Python SDK's knowledge hit carries the hit's information-flow label: who its
namespace declares may read it, whether a program wrote it and how its writer came by it.
A hit from a server that does not label reads `unknown`, never `members` or any other
audience."""

from __future__ import annotations

from loom.knowledge import _hit

_BASE = {"source_uri": "u", "chunk_idx": 0, "content": "c", "tags": [], "distance": 0.2}
_BASE |= {"similarity": 0.8}
_LABEL = {"audience_label": "internal", "machine_authored": True, "source_class": "imported"}


def test_a_labelled_hit_carries_its_label() -> None:
    hit = _hit(_BASE | _LABEL | {"_meta": {"ifc": {**_LABEL}}})
    assert (hit.audience_label, hit.machine_authored, hit.source_class) == (
        "internal",
        True,
        "imported",
    )


def test_a_hit_without_a_label_reads_unknown() -> None:
    """A server a release behind sends no label: fails when the hit reads as any
    audience."""
    hit = _hit(_BASE)
    assert (hit.audience_label, hit.machine_authored, hit.source_class) == ("unknown", False, "")


def test_a_document_read_in_pages_is_machine_authored_when_any_page_is() -> None:
    """A later page of a meeting or chat can serve a turn a program wrote: fails when the
    joined answer, or its `_meta` label, reads `false` beside such a page."""
    from loom.knowledge import _join_pages

    ifc = {"source_class": "imported", "audience_label": "internal", "machine_authored": False}
    first = {"content": "Ana: on it. ", "machine_authored": False, "_meta": {"ifc": ifc}}
    later = {"content": "Monitor: disk usage high.", "machine_authored": True}
    joined = _join_pages([first, later])
    assert joined["machine_authored"] is True
    assert joined["_meta"]["ifc"] == {**ifc, "machine_authored": True}
    assert first["_meta"]["ifc"]["machine_authored"] is False  # the page is left as read
    people = _join_pages([first, {**later, "machine_authored": False}])
    assert people["machine_authored"] is False and people["_meta"] == first["_meta"]

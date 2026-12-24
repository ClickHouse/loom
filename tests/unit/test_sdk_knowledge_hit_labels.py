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

"""An item's information-flow label names `unknown` for a source class that was not kept;
a tool result's label keeps reply order and names each distinct value once."""

from __future__ import annotations

from server.core import ifc


def test_a_row_stored_before_its_class_was_kept_reads_unknown() -> None:
    assert ifc.ifc_of("", "members", False).ifc.source_class == "unknown"
    assert ifc.ifc_of("derived", "members", False).ifc.source_class == "derived"


def _item(ref: str, cls: str, label: str, machine: bool = False) -> ifc.ResultItemLabel:
    return ifc.ResultItemLabel(
        ref=ref, namespace="team", source_class=cls, audience_label=label, machine_authored=machine
    )


def test_a_result_label_dedupes_and_keeps_reply_order() -> None:
    items = [
        _item("doc:b", "imported", "public"),
        _item("doc:a", "asserted", "members", machine=True),
        _item("doc:c", "imported", "public"),
    ]
    label = ifc.result_label(items, unlabelled=2)
    assert label == {
        "source_classes": ["asserted", "imported"],
        "audience_labels": ["members", "public"],
        "machine_authored": True,
        "items": items,
        "unlabelled": 2,
    }
    assert ifc.result_label([], 3)["machine_authored"] is False

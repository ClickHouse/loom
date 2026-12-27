"""An item's embedded parts placed by the readers of each
(server/knowledge/domain/parts.py)."""

from __future__ import annotations

from server.knowledge.domain import access_list
from server.knowledge.domain.parts import PLACEHOLDER, Part, Split, split_parts

FILE = access_list.AccessList(emails=("owner@example.com", "viewer@example.com"))
EDITORS = access_list.AccessList(emails=("owner@example.com",))
CUT = f"\n\n{PLACEHOLDER}\n"


def test_a_part_every_reader_of_the_item_reads_stays_inline() -> None:
    """Fails when a part is cut though its readers are the item's, a check time or a
    class on either list included."""
    same = access_list.AccessList(
        emails=("viewer@example.com", "owner@example.com"),
        checked_at="2030-05-01T12:00:00+00:00",
    )
    got = split_parts(["Body.\n", Part("comments", "# Comments\n- ok\n", same)], FILE)
    assert got == Split("Body.\n# Comments\n- ok\n")
    assert got.left_out == 0


def test_a_part_some_reader_of_the_item_cannot_read_is_cut_and_named() -> None:
    """Fails when a narrower part reaches the item's text, or leaves content in its
    place."""
    part = Part("comments", "# Comments\n- secret\n", EDITORS)
    got = split_parts(["Body.\n", part, "After.\n"], FILE)
    assert got.text == f"Body.\n{CUT}After.\n"
    assert "secret" not in got.text
    assert got.parts == (part,)
    assert got.left_out == 1


def test_a_wider_part_and_one_with_no_list_are_cut_too() -> None:
    """Fails when a part whose readers are not exactly the item's stays inline, or one
    whose upstream reports no list is counted as a part of its own."""
    wider = access_list.AccessList(emails=FILE.emails, anyone=True)
    got = split_parts([Part("a", "wide", wider), Part("b", "unknown", None)], FILE)
    assert got.text == CUT * 2
    assert [p.part_id for p in got.parts] == ["a"]
    assert got.without_list == 1
    assert got.left_out == 2


def test_an_empty_part_leaves_nothing() -> None:
    """Fails when a part with no text leaves a placeholder or counts as left out."""
    got = split_parts(["Body.", Part("comments", "", EDITORS)], FILE)
    assert got == Split("Body.")

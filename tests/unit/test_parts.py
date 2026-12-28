"""An item's embedded parts placed by the readers of each
(server/knowledge/domain/parts.py)."""

from __future__ import annotations

from server.knowledge.domain import access_list
from server.knowledge.domain.parts import PLACEHOLDER, cut, inline

FILE = access_list.AccessList(emails=("owner@example.com", "viewer@example.com"))
EDITORS = access_list.AccessList(emails=("owner@example.com",))


def test_a_part_every_reader_of_the_item_reads_stays_inline() -> None:
    """Fails when a part is cut though its readers are the item's, a check time or a
    class on either list included."""
    same = access_list.AccessList(
        emails=("viewer@example.com", "owner@example.com"),
        checked_at="2030-05-01T12:00:00+00:00",
        discoverability="named",
    )
    assert inline(same, FILE)


def test_a_part_some_reader_of_the_item_cannot_read_is_cut() -> None:
    """Fails when a narrower part may reach the item's text."""
    assert not inline(EDITORS, FILE)


def test_a_wider_or_unread_part_is_cut_too() -> None:
    """Fails when a part whose readers are not exactly the item's stays inline, an unread
    list included."""
    assert not inline(access_list.AccessList(emails=FILE.emails, anyone=True), FILE)
    assert not inline(access_list.UNREAD, FILE)


def test_a_cut_part_leaves_only_its_placeholder_on_a_line_of_its_own() -> None:
    """Fails when the placeholder moves the text before it or shares its last line."""
    assert cut("Body.") == f"Body.\n\n{PLACEHOLDER}\n"

"""The sentences a write drawn from per-item reads answers (`WITHHELD_MESSAGES`): each
one's bytes, which an agent relays, and that none names an item or a count."""

from __future__ import annotations

import re

import pytest

from server.memory.api.models_labels import WITHHELD_MESSAGES, WayForward, Withheld
from server.memory.app import labels
from server.memory.domain.labels import Resolved

EXPECTED = {
    ("kept", "derived_from_mirror"): (
        "Kept in your own scope: it draws on items that not every reader of the target may "
        "open. kept_in says where."
    ),
    ("kept", "per_item_label_too_wide"): (
        "Kept in your own scope: it draws on more restricted items than one shared row may "
        "carry. kept_in says where."
    ),
    ("withheld", "per_item_label_too_wide"): (
        "Stored in your own scope and served to you alone: it draws on more restricted items "
        "than one shared row may carry."
    ),
    ("labelled", "derived_from_mirror"): (
        "Stored for the target's readers that every item's list admits; readers the lists do "
        "not admit will not read it."
    ),
}


def test_each_message_is_pinned_byte_for_byte() -> None:
    assert dict(WITHHELD_MESSAGES) == EXPECTED


@pytest.mark.parametrize("key", sorted(EXPECTED))
def test_no_message_names_an_item_or_a_count(key: tuple[str, str]) -> None:
    message = WITHHELD_MESSAGES[key]
    assert not re.search(r"\d", message)
    assert "://" not in message and "acl-" not in message


def test_a_change_route_names_its_setting_and_a_link_route_its_page() -> None:
    kept = Resolved(
        "kept", person="p1@example.com", reason="derived_from_mirror", kept_in=("team", "p1")
    )
    for route in ("publish_in_dashboard", "request_publication"):
        link = labels._way(route, kept)
        assert (link.route, link.change, link.link) == (route, None, "/memories?namespace=team")
    for route in ("isolates_contexts", "label_person_writes"):
        way = labels._way(route, kept)
        assert (way.change, way.link) == (f"{route}=true", None)


def test_a_withheld_answer_lists_at_most_eight_ways_forward() -> None:
    way = WayForward(route="label_person_writes", change="label_person_writes=true")
    with pytest.raises(ValueError):
        Withheld(reason="derived_from_mirror", message="m", ways_forward=[way] * 9)

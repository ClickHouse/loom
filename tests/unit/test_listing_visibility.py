"""What list, inspect and update show of a chat channel or a tracker team and its item per
visibility, and which items the catalogue and those answers judge per viewer."""

from __future__ import annotations

import pytest

from server.knowledge.api.models_sources import KnowledgeSourceChannel, KnowledgeSourceTeam
from server.knowledge.domain.catalog_card import private_item
from server.knowledge.domain.listing_visibility import (
    NAME_ONLY_FIELDS,
    TEAM_NAME_ONLY_FIELDS,
    project,
    project_item,
    project_team,
)

ENTRY = KnowledgeSourceChannel(
    id="G0SEEDED01",
    name="seeded-private",
    status="ok",
    read_from="2026-12-01T00:00:00+00:00",
    read_floor="2026-11-01",
    oldest_seen="2026-11-02",
    beyond_api_window=3,
    documents=7,
    listing_state="fresh",
).model_dump()
ITEM = {"type": "channel", "id": "G0SEEDED01", "read_from": "2026-12-01T00:00:00+00:00"}


def test_full_shows_the_whole_entry_and_item() -> None:
    assert project(ENTRY, "full") == ENTRY
    assert project_item(ITEM, "full") == ITEM


def test_hidden_shows_nothing() -> None:
    assert project(ENTRY, "hidden") is None
    assert project_item(ITEM, "hidden") is None


def test_name_only_keeps_exactly_the_allowed_fields() -> None:
    shown = project(ENTRY, "name_only")
    assert shown is not None and set(shown) == NAME_ONLY_FIELDS
    assert (shown["name"], shown["listing_state"]) == ("seeded-private", "fresh")
    # What the admin is shown parses as a channel with no count and no reading position.
    channel = KnowledgeSourceChannel.model_validate(shown)
    assert channel.documents is None
    assert (channel.read_from, channel.oldest_seen, channel.beyond_api_window) == ("", "", 0)


def test_a_field_added_to_the_entry_later_is_not_shown_by_name_alone() -> None:
    """Fails when the projection is a deny-list: a count or member figure a later build
    adds to the entry would reach an admin the channel's copies do not admit."""
    shown = project({**ENTRY, "members_count": "12", "acl_state": "ok"}, "name_only")
    assert shown is not None and "members_count" not in shown and "acl_state" not in shown


def test_name_only_shows_an_item_by_type_and_id() -> None:
    assert project_item(ITEM, "name_only") == {"type": "channel", "id": "G0SEEDED01"}


TEAM = KnowledgeSourceTeam(
    id="t-sec",
    key="SEC",
    name="Security",
    status="ok",
    private=True,
    documents=4,
    listing_state="fresh",
    acl_state="members_over_limit",
).model_dump()


def test_a_team_by_name_alone_keeps_exactly_the_allowed_fields() -> None:
    """Fails when an admin the team's copies do not admit is shown their count or how the
    team's members were read."""
    shown = project_team(TEAM, "name_only")
    assert shown is not None and set(shown) == TEAM_NAME_ONLY_FIELDS
    team = KnowledgeSourceTeam.model_validate(shown)
    assert (team.name, team.private, team.listing_state) == ("Security", True, "fresh")
    assert team.documents is None and team.acl_state == ""
    assert project_team(TEAM, "full") == TEAM and project_team(TEAM, "hidden") is None


@pytest.mark.parametrize(
    ("mirrored", "private_source", "held", "private"),
    [
        (True, True, True, True),  # each copy admits its own list
        (True, True, False, True),
        (True, False, True, True),
        (True, False, False, True),
        # A followed channel a source of private channels does not read: waiting for its
        # notice, left out by the follow limit before it was read, an older source's, stopped.
        (False, True, False, True),
        (False, True, True, False),  # read for every reader of the namespace
        (False, False, False, False),  # a public channel is in the open, read or not
        (False, False, True, False),
    ],
)
def test_which_items_are_judged_per_viewer(
    mirrored: bool, private_source: bool, held: bool, private: bool
) -> None:
    assert private_item(mirrored=mirrored, private_source=private_source, held=held) is private

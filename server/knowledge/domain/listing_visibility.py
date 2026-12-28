"""What a caller is shown of one channel of a chat source or one team of a tracker
source, and of the item that names it, in the answers of `knowledge.source.list`,
`inspect` and `update`, once `catalog_card.visible_item` has judged the container for
that caller (docs/architecture/document-sources.md, A private container in listings).
Pure.

A projection is an allow-list: a field added to a channel's or a team's entry later
reaches a namespace admin the container's copies do not admit only once NAME_ONLY_FIELDS
or TEAM_NAME_ONLY_FIELDS names it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.knowledge.domain.catalog_card import Visibility

# Not a setting: what a namespace admin whom a private channel's copies do not admit is
# shown of it, and an admin of a channel a propose item offered, enough to confirm a
# waiting or offered channel and add the app; no count and no reading position.
NAME_ONLY_FIELDS: Final = frozenset(
    {
        "id",
        "name",
        "status",
        "follow",
        "pending_since",
        "confirmed_at",
        "listing_state",
        "origin",
        "proposed_since",
        "hint",
    }
)
# What the same admin is shown of a tracker team: its name, state and whether it is
# private, its source's listing state, and how many issues a withheld team leaves out; no
# count of its copies and no read of its members.
TEAM_NAME_ONLY_FIELDS: Final = frozenset(
    {"id", "key", "name", "status", "private", "listing_state", "withheld"}
)
# What the same admin is shown of the channel or team item that names it.
_ITEM_NAME_ONLY: Final = frozenset({"type", "id"})


def project(entry: Mapping[str, Any], visibility: Visibility) -> dict[str, Any] | None:
    """A channel's entry as a caller with `visibility` is shown it: whole for `full`, its
    NAME_ONLY_FIELDS for `name_only`, None for `hidden`."""
    return _kept(entry, visibility, NAME_ONLY_FIELDS)


def project_team(entry: Mapping[str, Any], visibility: Visibility) -> dict[str, Any] | None:
    """A tracker team's entry as a caller with `visibility` is shown it: whole for `full`,
    its TEAM_NAME_ONLY_FIELDS for `name_only`, None for `hidden`."""
    return _kept(entry, visibility, TEAM_NAME_ONLY_FIELDS)


def project_item(item: Mapping[str, Any], visibility: Visibility) -> dict[str, Any] | None:
    """A channel or team item (`{"type": "channel", "id", "read_from"}`) as a caller with
    `visibility` is shown it: whole for `full`, its type and id for `name_only`, None for
    `hidden`."""
    return _kept(item, visibility, _ITEM_NAME_ONLY)


def _kept(
    entry: Mapping[str, Any], visibility: Visibility, name_only: frozenset[str]
) -> dict[str, Any] | None:
    if visibility == "full":
        return dict(entry)
    if visibility == "name_only":
        return {k: v for k, v in entry.items() if k in name_only}
    return None

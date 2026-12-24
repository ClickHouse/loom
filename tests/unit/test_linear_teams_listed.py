"""What `knowledge.source.list` and `.inspect` show of a tracker source's teams
(`server.knowledge.app.tracker_sources`), each team judged by `source_items_view`: on a
source every reader of its namespace reads, a public team to every caller and a private
team it withholds or no longer sees in full to a platform admin, by name and withheld
count to a namespace admin, to no one else, whose items leave out the private team's item
too; on a source that keeps private teams for their members, read from its mirror state,
a team in full to a reader its copies admit, by name and state to a namespace admin they
do not admit, to no one else, and a team item no state names as such a team."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Mapping
from typing import Any

import pytest

from server.knowledge.app import source_items_view, tracker_sources
from server.knowledge.domain.kinds.linear import (
    TEAM_NOT_VISIBLE,
    TEAM_OK,
    TEAM_PRIVATE,
    TEAMS_STATE,
)
from server.knowledge.domain.listing_visibility import TEAM_NAME_ONLY_FIELDS
from server.knowledge.domain.sources import KnowledgeSource

SRC = KnowledgeSource("acme", "eng", "tracker", "linear", "id-1", items=[{"type": "workspace"}])
TEAMS = {
    "t-ops": {"key": "OPS", "name": "Operations", "status": TEAM_OK, "documents": "4"},
    "t-sec": {
        "key": "SEC",
        "name": "Security",
        "status": TEAM_PRIVATE,
        "private": True,
        "withheld": "7",
        "documents": "2",
    },
    "t-eng": {"key": "ENG", "name": "engineering", "status": TEAM_OK, "documents": "9"},
}
STATE = {"detail": json.dumps({TEAMS_STATE: TEAMS})}
MIRRORED = KnowledgeSource(
    "acme",
    "eng",
    "tracker",
    "linear",
    "id-2",
    items=[{"type": "team", "id": "t-ops"}, {"type": "team", "id": "t-sec"}],
    access="mirrored",
    kind_options={"private_teams": {"access": "members"}},
)
MIRROR_TEAMS = {
    "t-ops": {"key": "OPS", "name": "Operations", "status": TEAM_OK, "documents": "4"},
    "t-sec": {
        "key": "SEC",
        "name": "Security",
        "status": TEAM_OK,
        "private": "1",
        "documents": "3",
        "acl_state": "ok",
    },
}


class _Plan:
    """A marked mirror plan holding a current listing of the mirrored source."""

    marked, unread, failed = True, False, False

    def serves(self, namespace: str, source: str) -> bool:
        return source == MIRRORED.source_id


def _seen(
    src: KnowledgeSource,
    *,
    platform: bool = False,
    admin: bool = False,
    counts: Mapping[str, int] | None = None,
    mirror_teams: Mapping[str, Any] | None = None,
) -> source_items_view.Seen:
    """What `source_items_view.read` answers: `mirror_teams` the teams of the mirrored
    source's own state, none when it could not be read."""
    states = {}
    if mirror_teams is not None:
        states[MIRRORED.source_id] = {"detail": json.dumps({TEAMS_STATE: mirror_teams})}
    return source_items_view.Seen(
        platform,
        frozenset([src.source_id]) if admin else frozenset(),
        "knowledge.source.list",
        _Plan(),  # type: ignore[arg-type]  # the plan's reads the view asks
        {src.source_id: dict(counts)} if counts is not None else {},
        team_states=states,
    )


def _listed(
    src: KnowledgeSource = SRC, state: Mapping[str, str] = STATE, **kw: Any
) -> dict[str, Any]:
    return asyncio.run(tracker_sources.listed(src, state, _seen(src, **kw)))


def test_a_platform_admin_sees_every_team_in_name_order() -> None:
    out = _listed(platform=True)
    assert [t.key for t in out["teams"]] == ["ENG", "OPS", "SEC"] and out["teams_total"] == 3
    sec = out["teams"][2]
    assert sec.private and sec.withheld == 7 and sec.documents == 2
    assert out["teams"][0].withheld is None and out["teams"][0].documents == 9


def test_a_namespace_admin_sees_a_private_team_by_name_and_withheld_count() -> None:
    sec = _listed(admin=True)["teams"][2]
    assert (sec.name, sec.withheld, sec.documents) == ("Security", 7, None)


def test_another_caller_sees_only_the_public_teams() -> None:
    out = _listed()
    assert [t.key for t in out["teams"]] == ["ENG", "OPS"] and out["teams_total"] == 2
    assert [t.documents for t in out["teams"]] == [9, 4]  # as the last turn counted them


def test_a_source_of_projects_answers_no_teams() -> None:
    projects = KnowledgeSource("acme", "eng", "tracker", "linear", "id-1", items=[{"id": "p1"}])
    assert _listed(projects, platform=True, admin=True) == {}


TEAM_ITEMS = [{"type": "team", "id": "t-ops"}, {"type": "team", "id": "t-sec"}]


@pytest.mark.parametrize(("platform", "admin"), [(True, False), (False, True)])
def test_an_admin_is_answered_every_team_item(platform: bool, admin: bool) -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    assert _listed(src, platform=platform, admin=admin)["items"] == TEAM_ITEMS


def test_another_caller_is_answered_no_item_of_a_private_team() -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    out = _listed(src)
    # No item names the private team, so none says it exists.
    assert out["items"] == [{"type": "team", "id": "t-ops"}]


def test_a_team_no_turn_listed_yet_keeps_its_item() -> None:
    src = dataclasses.replace(SRC, items=[*TEAM_ITEMS, {"type": "team", "id": "t-new"}])
    assert {"type": "team", "id": "t-new"} in _listed(src)["items"]


# A private team the key's account no longer sees keeps `private`, its name and its key.
GONE = {
    **TEAMS,
    "t-sec": {"key": "SEC", "name": "Security", "status": TEAM_NOT_VISIBLE, "private": "1"},
}
GONE_STATE = {"detail": json.dumps({TEAMS_STATE: GONE})}


def test_a_private_team_no_longer_seen_is_shown_to_no_ordinary_reader() -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    out = _listed(src, GONE_STATE)
    assert [t.key for t in out["teams"]] == ["ENG", "OPS"]
    assert out["items"] == [{"type": "team", "id": "t-ops"}]
    assert "Security" not in json.dumps([t.model_dump() for t in out["teams"]])


def test_a_private_team_no_longer_seen_is_named_to_an_admin_and_whole_to_a_platform_admin() -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    named = _listed(src, GONE_STATE, admin=True)
    sec = next(t for t in named["teams"] if t.id == "t-sec")
    assert (sec.name, sec.private, sec.documents) == ("Security", True, None)
    assert {"type": "team", "id": "t-sec"} in named["items"]
    whole = _listed(src, GONE_STATE, platform=True)
    assert next(t for t in whole["teams"] if t.id == "t-sec").status == TEAM_NOT_VISIBLE


# A source that keeps private teams for their members: its state lives in the mirror.


def _mirrored(**kw: Any) -> dict[str, Any]:
    # The namespace row a list read holds is not the mirrored source's.
    kw.setdefault("mirror_teams", MIRROR_TEAMS)
    return asyncio.run(tracker_sources.listed(MIRRORED, {}, _seen(MIRRORED, **kw)))


def test_a_member_sees_a_private_team_in_full_counted_over_the_copies_that_admit_it() -> None:
    out = _mirrored(counts={"team:t-ops": 4, "team:t-sec": 1})
    sec = next(t for t in out["teams"] if t.id == "t-sec")
    assert (sec.documents, sec.acl_state, sec.listing_state) == (1, "ok", "fresh")
    assert out["items"] == MIRRORED.items


def test_an_admin_the_copies_do_not_admit_sees_a_private_team_by_name_and_state() -> None:
    out = _mirrored(admin=True, counts={"team:t-ops": 4})
    sec = next(t for t in out["teams"] if t.id == "t-sec")
    assert sec.model_dump(exclude_defaults=True).keys() <= TEAM_NAME_ONLY_FIELDS
    assert (sec.name, sec.private, sec.listing_state) == ("Security", True, "fresh")
    assert sec.documents is None and sec.acl_state == ""


def test_another_reader_sees_only_the_teams_whose_copies_admit_them() -> None:
    out = _mirrored(counts={"team:t-ops": 4})
    assert [t.id for t in out["teams"]] == ["t-ops"] and out["teams_total"] == 1
    assert out["items"] == [{"type": "team", "id": "t-ops"}]


def test_a_platform_admin_sees_every_team_of_the_mirror() -> None:
    out = _mirrored(platform=True, counts={"team:t-ops": 4, "team:t-sec": 3})
    assert [(t.id, t.documents) for t in out["teams"]] == [("t-ops", 4), ("t-sec", 3)]


SEC_ITEM = {"type": "team", "id": "t-sec", "include": ["issues"]}


@pytest.mark.parametrize(
    ("viewer", "items"),
    [("platform", [SEC_ITEM]), ("admin", [{"type": "team", "id": "t-sec"}]), ("other", [])],
)
def test_a_team_item_no_mirror_state_names_is_shown_as_a_team_that_admits_no_one(
    viewer: str, items: list[dict[str, Any]]
) -> None:
    # No state: before the first turn, or a read that failed (`source_items_view.read`).
    src = dataclasses.replace(MIRRORED, items=[SEC_ITEM])
    seen = _seen(src, platform=viewer == "platform", admin=viewer == "admin", counts={})
    out = asyncio.run(tracker_sources.listed(src, {}, seen))
    assert out["teams"] == [] and out["items"] == items

"""What `knowledge.source.list` and `.inspect` show of a tracker source's teams
(`server.knowledge.app.tracker_sources`): a public team to every caller, a private team by
name and withheld count to a namespace admin, to no one else, whose items leave out the
private team's item too. platform_admin is no namespace admin, so it is anyone else."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.knowledge.app import source_controls, tracker_sources
from server.knowledge.domain.kinds.linear import TEAM_OK, TEAM_PRIVATE, TEAMS_STATE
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


def _listed(
    monkeypatch: pytest.MonkeyPatch, *, admin: bool, src: KnowledgeSource = SRC
) -> dict[str, Any]:
    async def is_admin(org: str, namespace: str) -> bool:
        return admin

    monkeypatch.setattr(source_controls, "is_admin", is_admin)
    return asyncio.run(tracker_sources.listed(src, STATE))


def test_a_namespace_admin_sees_every_team_in_name_order(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _listed(monkeypatch, admin=True)
    assert [t.key for t in out["teams"]] == ["ENG", "OPS", "SEC"] and out["teams_total"] == 3
    assert out["teams"][0].withheld is None and out["teams"][0].documents == 9


def test_a_namespace_admin_sees_a_private_team_by_name_and_withheld_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sec = _listed(monkeypatch, admin=True)["teams"][2]
    assert (sec.name, sec.withheld, sec.documents) == ("Security", 7, None)


def test_another_caller_sees_only_the_public_teams(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _listed(monkeypatch, admin=False)
    assert [t.key for t in out["teams"]] == ["ENG", "OPS"] and out["teams_total"] == 2


def test_a_source_of_projects_answers_no_teams(monkeypatch: pytest.MonkeyPatch) -> None:
    projects = KnowledgeSource("acme", "eng", "tracker", "linear", "id-1", items=[{"id": "p1"}])
    assert _listed(monkeypatch, admin=True, src=projects) == {}


TEAM_ITEMS = [{"type": "team", "id": "t-ops"}, {"type": "team", "id": "t-sec"}]


def test_an_admin_is_answered_every_team_item(monkeypatch: pytest.MonkeyPatch) -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    assert _listed(monkeypatch, admin=True, src=src)["items"] == TEAM_ITEMS


def test_another_caller_is_answered_no_item_of_a_private_team(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = dataclasses.replace(SRC, items=TEAM_ITEMS)
    out = _listed(monkeypatch, admin=False, src=src)
    # No item names the private team, so none says it exists.
    assert out["items"] == [{"type": "team", "id": "t-ops"}]

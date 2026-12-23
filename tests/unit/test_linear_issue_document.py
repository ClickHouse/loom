"""The `linear` kind's documents (server/knowledge/domain/kinds/linear.py): an issue as one
discussion document with its comments as turns and its people keyed by the tracker's user
id, the other data sets' plain documents, the addresses each lives at, a team's privacy
and the filters a turn reads by. Every node is made up here."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.kinds.base import NativeDocument

ORG = "9a8b7c6d-0000-4000-8000-000000000000"
ISSUE = "00000000-0000-4000-8000-000000000001"
TEAM = "00000000-0000-4000-8000-000000009001"


def _issue(**kw: Any) -> dict[str, Any]:
    return {
        "id": ISSUE,
        "identifier": "ENG-1",
        "title": "Planner picks the wrong join",
        "description": "The planner keeps a nested loop.",
        "priorityLabel": "High",
        "url": "https://tracker.example.com/acme/issue/ENG-1",
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-02T00:00:00.000Z",
        "archivedAt": None,
        "team": {"id": TEAM, "key": "ENG", "name": "Engineering"},
        "state": {"name": "In Progress", "type": "started"},
        "project": {"id": "p", "name": "Query engine"},
        "creator": {"id": "u-1", "displayName": "Ann", "app": False},
        "botActor": None,
        "assignee": {"displayName": "Bo"},
        "labels": {"nodes": [{"name": "bug"}, {"name": "planner"}]},
        **kw,
    }


def _comment(n: int, **kw: Any) -> dict[str, Any]:
    return {
        "id": f"c-{n}",
        "body": f"Comment {n}.",
        "url": f"https://tracker.example.com/acme/comment/{n}",
        "createdAt": f"2026-01-01T0{n}:00:00.000Z",
        "updatedAt": f"2026-01-01T0{n}:00:00.000Z",
        "archivedAt": None,
        "user": {"id": f"u-{n + 1}", "displayName": f"Person {n}", "app": False},
        "botActor": None,
        **kw,
    }


def _document(node: dict[str, Any], comments: list[dict[str, Any]]) -> NativeDocument:
    doc = kind.issue_document(
        ORG, node, comments, revision=node["updatedAt"], max_bytes=DOCUMENT_MAX_BYTES
    )
    assert doc is not None
    return doc


def test_an_issue_is_one_document_whose_turns_are_its_body_and_comments() -> None:
    doc = _document(_issue(), [_comment(1), _comment(2, archivedAt="2026-01-03T00:00:00.000Z")])
    assert doc.source_uri == f"linear://{ORG}/issue/{ISSUE}"
    assert doc.title == "ENG-1 Planner picks the wrong join"
    assert doc.item_type == kind.ISSUE_TYPE and doc.status == "current"
    assert "The planner keeps a nested loop." in doc.text and "Comment 1." in doc.text
    assert "Comment 2." not in doc.text  # an archived comment is left out
    assert doc.turn_map is not None
    assert {"uid:linear:u-1", "uid:linear:u-2"} <= set(doc.turn_map.speaker_keys())
    assert doc.tags == (
        "team:ENG",
        "project:Query engine",
        "state:In Progress",
        "label:bug",
        "label:planner",
        "priority:High",
    )


def test_an_integration_s_issue_is_written_as_a_bot_s() -> None:
    doc = _document(_issue(botActor={"name": "Importer"}), [])
    assert doc.author_kind == "bot"
    app = _document(_issue(creator={"id": "u-9", "displayName": "Sync", "app": True}), [])
    assert app.author_kind == "bot"


def test_an_archived_issue_is_stored_archived() -> None:
    assert _document(_issue(archivedAt="2026-01-05T00:00:00.000Z"), []).status == "archived"


def test_a_revision_takes_a_later_comment_change() -> None:
    node = _issue()
    assert kind.revision_of(node, "") == node["updatedAt"]
    assert kind.revision_of(node, "2026-01-09T00:00:00.000Z") == "2026-01-09T00:00:00.000Z"
    assert kind.revision_of(node, "2025-12-01T00:00:00.000Z") == node["updatedAt"]


@pytest.mark.parametrize(
    "visibility, private", [("public", False), ("private", True), (None, True), ("other", True)]
)
def test_a_team_is_private_unless_it_says_public(visibility: Any, private: bool) -> None:
    assert kind.team_private(visibility) is private


def test_each_data_set_lives_at_its_own_address() -> None:
    assert kind.parse_address(f"linear://{ORG}/issue/{ISSUE}") == kind.LinearAddress(
        ORG, "issue", ISSUE
    )
    assert kind.parse_address("https://tracker.example.com/acme/document/x") is None
    assert kind.document_id(f"linear://{ORG}/project-update/{ISSUE}", {}) == {"id": ISSUE}


def test_the_other_data_sets_name_people_by_display_name_alone() -> None:
    update = {
        "id": ISSUE,
        "body": "On track for the release.",
        "health": "onTrack",
        "url": "https://tracker.example.com/acme/update/1",
        "createdAt": "2026-01-04T00:00:00.000Z",
        "updatedAt": "2026-01-04T00:00:00.000Z",
        "project": {"id": "p", "name": "Query engine"},
        "user": {"displayName": "Ann", "app": False},
    }
    doc = kind.project_update_document(ORG, update, revision=update["updatedAt"])
    assert doc.source_uri == f"linear://{ORG}/project-update/{ISSUE}"
    assert doc.title == "Query engine update 2026-01-04" and "Health: on track" in doc.text
    assert doc.turn_map is None and doc.tags == ("project:Query engine",)
    need = {
        "id": ISSUE,
        "body": "Needs single sign-on.",
        "url": "",
        "createdAt": "2026-01-04T00:00:00.000Z",
        "updatedAt": "2026-01-04T00:00:00.000Z",
        "customer": {"name": "Acme"},
        "issue": {"identifier": "ENG-1"},
        "project": None,
    }
    request = kind.customer_request_document(ORG, need, revision=need["updatedAt"])
    assert request.title == "Customer request: Acme on ENG-1"
    assert "Needs single sign-on." in request.text


def test_the_filters_name_the_teams_and_a_workspace_names_none() -> None:
    since = "2026-01-01T00:00:00.000Z"
    assert kind.issue_filter([TEAM], since) == {
        "team": {"id": {"in": [TEAM]}},
        "updatedAt": {"gt": since},
    }
    assert kind.issue_filter(None) == {}
    assert kind.comment_filter([TEAM], since) == {
        "issue": {"team": {"id": {"in": [TEAM]}}},
        "updatedAt": {"gt": since},
    }
    assert kind.set_filter("projects", [TEAM]) == {
        "accessibleTeams": {"some": {"id": {"in": [TEAM]}}}
    }
    requests = kind.set_filter("customer_requests", [TEAM])
    assert requests["or"][0] == {"issue": {"team": {"id": {"in": [TEAM]}}}}

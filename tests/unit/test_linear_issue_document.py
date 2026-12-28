"""The `linear` kind's documents (server/knowledge/domain/kinds/linear.py): an issue as one
discussion document with its comments and its field changes as turns and its people keyed
by the tracker's user id, the other data sets' plain documents, the addresses each lives at, a team's privacy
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


def _change(n: int, **kw: Any) -> dict[str, Any]:
    return {
        "id": f"h-{n:05d}",
        "createdAt": f"2026-01-0{1 + n // 1440}T{n // 60 % 24:02d}:{n % 60:02d}:00.000Z",
        "actor": {"id": "u-7", "displayName": "Cy", "app": False},
        "botActor": None,
        **kw,
    }


def test_one_history_node_is_one_change_for_each_field_it_set() -> None:
    node = _change(
        1,
        fromState={"name": "Todo"},
        toState={"name": "In Progress"},
        fromAssignee=None,
        toAssignee={"displayName": "Bo"},
        fromPriority=3,
        toPriority=1,
        addedLabels=[{"name": "bug"}, {"name": "planner"}],
        removedLabels=[{"name": "triage"}],
        fromCycle={"number": 4, "name": None},
        toCycle={"number": 5, "name": "Sprint 5"},
        fromTitle="Old",
        toTitle="New",
        toProject={"name": "Query engine"},
    )
    url = _issue()["url"]
    events = kind.field_changes([node], kind.EVENT_FIELDS["linear"], issue_url=url)
    assert [(e.field, e.from_value, e.to_value) for e in events] == [
        ("status", "Todo", "In Progress"),
        ("assignee", "", "Bo"),
        ("priority", "Medium", "Urgent"),
        ("project", "", "Query engine"),
        ("cycle", "Cycle 4", "Sprint 5"),
        ("title", "Old", "New"),
        ("labels", "triage", "bug, planner"),
    ]
    assert {(e.actor, e.actor_id, e.actor_non_human, e.url) for e in events} == {
        ("Cy", "u-7", False, url)
    }
    # The fields chosen alone, and a node that changed none of them gives nothing.
    two = kind.field_changes([node], ("status", "assignee"), issue_url=url)
    assert [e.field for e in two] == ["status", "assignee"]
    assert (
        kind.field_changes([_change(2, fromTitle="A", toTitle="B")], ("status",), issue_url=url)
        == ()
    )
    # A change by an integration is a bot's.
    (by_bot,) = kind.field_changes(
        [_change(3, actor=None, botActor={"name": "Importer"}, toState={"name": "Done"})],
        ("status",),
        issue_url=url,
    )
    assert (by_bot.actor, by_bot.actor_id, by_bot.actor_non_human) == ("Importer", "", True)


def test_an_issue_s_changes_follow_its_comments_as_history_turns() -> None:
    nodes = [_change(n, fromState={"name": "Todo"}, toState={"name": "Done"}) for n in (600, 601)]
    history = kind.history_of(nodes, [], ("status",), issue_url=_issue()["url"])
    doc = kind.issue_document(
        ORG,
        _issue(),
        [_comment(1)],
        revision="r",
        max_bytes=DOCUMENT_MAX_BYTES,
        history=history,
    )
    assert doc is not None and doc.turn_map is not None
    assert doc.text.endswith(
        "History\n\nCy changed status at 2026-01-01T10:00:00Z: Todo → Done\n\n"
        "Cy changed status at 2026-01-01T10:01:00Z: Todo → Done"
    )
    assert [t.turn_kind for t in doc.turn_map.turns] == ["", "", "event", "event"]
    assert "uid:linear:u-7" in doc.turn_map.speaker_keys()
    assert doc.counts["events_folded"] == 0


def _history_document(history: Any) -> NativeDocument:
    doc = kind.issue_document(
        ORG,
        _issue(),
        [],
        revision="r",
        max_bytes=DOCUMENT_MAX_BYTES,
        history=history,
        events_max=3,
    )
    assert doc is not None
    return doc


def test_a_history_past_its_read_bound_leads_with_its_oldest_change_and_says_more_than() -> None:
    url = _issue()["url"]
    newest = [_change(n, toState={"name": f"S{n}"}) for n in range(100, 104)]
    oldest = [_change(n, toState={"name": f"S{n}"}) for n in (1, 2, 3)]
    history = kind.history_of(newest, oldest, ("status",), issue_url=url)
    assert history.more and history.total == 7
    assert [e.to_value for e in history.events] == ["S1", "S100", "S101", "S102", "S103"]
    doc = _history_document(history)
    assert "→ S1\n\nMore than 4 changes between 2026-01-01 and 2026-01-01 are not included." in (
        doc.text
    )
    assert doc.counts["events_folded"] == 4


def test_an_oldest_page_that_reaches_the_newest_read_completes_the_history() -> None:
    url = _issue()["url"]
    newest = [_change(n, toState={"name": f"S{n}"}) for n in range(100, 104)]
    oldest = [_change(n, toState={"name": f"S{n}"}) for n in (1, 2, 100)]
    history = kind.history_of(newest, oldest, ("status",), issue_url=url)
    assert not history.more and history.total is None
    assert [e.to_value for e in history.events] == ["S1", "S2", "S100", "S101", "S102", "S103"]
    doc = _history_document(history)
    assert "→ S1\n\n3 changes between 2026-01-01 and 2026-01-01 are not included." in doc.text
    assert doc.counts["events_folded"] == 3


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


def test_a_revision_carries_the_digest_of_history_fields_other_than_the_default() -> None:
    node = _issue()
    assert kind.history_digest(("status", "assignee")) == ""
    digest = kind.history_digest(("status",))
    assert len(digest) == 8 and digest != kind.history_digest(())
    assert kind.revision_of(node, "", digest) == f"{node['updatedAt']}#{digest}"
    # A stored revision is read by its time, under whichever digest it carries.
    stored = "2026-01-09T00:00:00.000Z#0badc0de"
    assert kind.revision_of(node, stored, digest) == f"2026-01-09T00:00:00.000Z#{digest}"
    assert kind.revision_of(node, stored) == "2026-01-09T00:00:00.000Z"
    assert kind.later("2026-01-08T00:00:00.000Z", stored) == stored
    assert (kind.digest_of(stored), kind.revision_time(stored)) == (
        "0badc0de",
        "2026-01-09T00:00:00.000Z",
    )
    state = {**node, "comments": {"nodes": []}}
    assert kind.issue_revision(state, stored, None, digest) == f"2026-01-09T00:00:00.000Z#{digest}"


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

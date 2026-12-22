"""The tags and metadata a tracker source of teams writes through `native_write`: an
issue's request carries the source's base tags, the issue's own tags, its creation tag and,
unless the source turns author tags off, its author's tag; a project document carries its
project's tag and no author tag by default. Over the sync world of
test_knowledge_source_sync and the tracker fake."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from server.knowledge.domain.kinds import linear as kind
from tests.unit.linear_fake import ORG_ID, FakeTracker, uid
from tests.unit.test_knowledge_source_sync import _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_linear_teams_turn import _sync, _team, _teams_source
from tests.unit.test_linear_teams_turn import tracker as tracker  # the fixture

ISSUE = kind.address(ORG_ID, "issue", uid(1))
DOCUMENT = "https://tracker.example.com/acme/documents/1"


def _written(world: _World, tracker: FakeTracker, **options: Any) -> dict[str, Any]:
    eng = tracker.team(1, "ENG")
    planner = {"id": uid(8009), "name": "Planner"}
    ana = {"id": uid(501), "displayName": "Ana", "app": False}
    tracker.issue(1, eng, updated=10, project=planner, creator=ana)
    tracker.node(
        "documents",
        1,
        updated=11,
        title="Join notes",
        project=planner,
        creator={"displayName": "Ben"},
    )
    source = _teams_source(_team(eng, include=["issues", "documents"]))
    world.sources = [dataclasses.replace(source, kind_options=options)]
    _sync()
    return {inp.source_uri: inp for inp, _ in world.upserts}


def test_an_issue_carries_the_base_its_own_creation_and_author_tags(
    world: _World, tracker: FakeTracker
) -> None:
    issue = _written(world, tracker)[ISSUE]
    assert {
        "source-kind:design_doc",
        f"source:{world.sources[0].name}",
        "team:ENG",
        "project:Planner",
        "state:In Progress",
        "label:bug",
        "priority:High",
        "author:Ana",
    } <= set(issue.tags)
    assert any(t.startswith("created:") for t in issue.tags)
    assert issue.metadata["ingested_format"] == "markdown"
    assert issue.metadata["ingested_from"] == uid(1)


def test_a_source_with_author_tags_off_writes_no_issue_author_tag(
    world: _World, tracker: FakeTracker
) -> None:
    issue = _written(world, tracker, author_tags=False)[ISSUE]
    assert not any(t.startswith("author:") for t in issue.tags)
    assert "team:ENG" in issue.tags


@pytest.mark.parametrize("options", [{}, {"author_tags": False}], ids=["default", "off"])
def test_a_project_document_carries_its_project_tag_and_no_author_tag(
    world: _World, tracker: FakeTracker, options: dict[str, Any]
) -> None:
    doc = _written(world, tracker, **options)[DOCUMENT]
    assert {"source-kind:design_doc", "project:Planner"} <= set(doc.tags)
    assert not any(t.startswith("author:") for t in doc.tags)
    assert doc.metadata["source_author"] == "Ben"
    assert doc.metadata["ingested_format"] == "markdown"
    assert doc.metadata["ingested_from"] == uid(8001)

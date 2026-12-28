"""What `knowledge.source.add` and `.update` refuse of a tracker source's team and
workspace items before anything is asked of the tracker: data sets named outside an item,
items no one source reads together, customer requests outside a restricted namespace, and
the migration gate the new item shapes need, the check's count of withheld teams, and the
project entries an update to team items drops. The handler cases run over the source
registry of test_knowledge_source_slack and the API of `tests.unit.linear_fake`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSync,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_gates
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import LINEAR_ISSUES_MIGRATION, MAX_PROJECTS, MAX_TEAMS
from tests.unit.linear_fake import FakeTracker
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

PROJECT = "0b6f1a52-3c1e-4a57-9d1b-5f2a9e7c4d10"
KEY = "lin_api_unit-test-key"


def test_a_tracker_source_takes_its_data_sets_inside_its_items() -> None:
    with pytest.raises(BadConfigError, match="set per team") as refused:
        app._include(["issues"], "linear")
    assert refused.value.extra["reason"] == "include"
    assert app._include(None, "linear") is None


@pytest.mark.parametrize(
    ("items", "mode", "match"),
    [
        ([{"type": "team", "key": "ENG"}], "connected", "need a shared source"),
        (
            [{"type": "team", "key": "ENG"}, {"type": "project", "id": PROJECT}],
            "shared",
            "projects or teams",
        ),
        ([{"type": "workspace"}, {"type": "team", "key": "ENG"}], "shared", "remove the team"),
    ],
)
def test_items_no_source_reads_together_are_refused_on_add(
    items: list[dict[str, Any]], mode: str, match: str
) -> None:
    sent = app.KnowledgeSourceAddInput(
        org="acme",
        namespace="eng",
        name="tracker",
        kind="linear",
        items=items,
        credential_mode=mode,
    )
    with pytest.raises(BadConfigError, match=match):
        app._registration(sent, "linear", ["items"])


def test_a_tracker_source_with_no_item_is_told_each_form_s_bound() -> None:
    sent = app.KnowledgeSourceAddInput(
        org="acme", namespace="eng", name="tracker", kind="linear", items=[]
    )
    with pytest.raises(BadConfigError) as refused:
        app._registration(sent, "linear", ["items"])
    assert str(refused.value) == (
        f"items: 1 to {MAX_PROJECTS} project items, 1 to {MAX_TEAMS} team items or one "
        "workspace item"
    )


def _restricted(monkeypatch: pytest.MonkeyPatch, answer: bool | None) -> list[str]:
    asked: list[str] = []

    async def is_restricted(org: str, namespace: str) -> bool:
        asked.append(namespace)
        if answer is None:
            raise ClassificationUnavailable("unread")
        return answer

    monkeypatch.setattr(app.namespace_classification, "is_restricted", is_restricted)
    return asked


CUSTOMER = [{"type": "team", "id": "t1", "include": ["issues", "customer_requests"]}]


def test_customer_requests_need_a_restricted_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _restricted(monkeypatch, False)
    with pytest.raises(BadConfigError, match="only on a restricted namespace") as refused:
        asyncio.run(app._require_customer_requests("acme", "eng", "linear", CUSTOMER))
    assert refused.value.extra["reason"] == "namespace_not_restricted"
    _restricted(monkeypatch, True)
    asyncio.run(app._require_customer_requests("acme", "eng", "linear", CUSTOMER))


def test_an_unread_classification_refuses_customer_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _restricted(monkeypatch, None)
    with pytest.raises(BackendUnavailableError, match="classification unavailable"):
        asyncio.run(app._require_customer_requests("acme", "eng", "linear", CUSTOMER))


def test_items_without_customer_requests_read_no_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _restricted(monkeypatch, None)
    items = [{"type": "team", "id": "t1"}, {"type": "workspace"}, {"id": "p1"}]
    asyncio.run(app._require_customer_requests("acme", "eng", "linear", items))
    assert asked == []


@pytest.mark.parametrize(
    ("items", "gate"),
    [
        ([{"type": "project", "id": "p1"}], 0),
        ([{"type": "team", "id": "t1"}], LINEAR_ISSUES_MIGRATION),
        ([{"type": "workspace"}], LINEAR_ISSUES_MIGRATION),
    ],
)
def test_team_and_workspace_items_wait_for_their_migration(
    items: list[dict[str, Any]], gate: int
) -> None:
    assert source_gates.gate_of("linear", items, {}, {}) == gate


@pytest.fixture
def tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
    return FakeTracker().install(monkeypatch)


def _add(*items: dict[str, Any]) -> KnowledgeSourceAddInput:
    return KnowledgeSourceAddInput(
        org=ORG, namespace=NS, name="tracker", kind="linear", items=list(items), credential=KEY
    )


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="tracker", **kw)


def test_an_add_of_a_team_waits_for_every_process_to_run_the_migration(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    world.fleet.update(ready=False, runs=LINEAR_ISSUES_MIGRATION - 1)
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add({"type": "team", "id": eng})))
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert LINEAR_ISSUES_MIGRATION in world.fleet["asked"]
    assert world.store.rows == {}
    # Once every process runs it, the same add stores the source.
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "team", "id": eng})))
    assert world.store.rows[(ORG, NS, "tracker")].items == [{"type": "team", "id": eng}]


def test_an_update_of_a_team_s_data_sets_waits_for_every_process_to_run_the_migration(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "team", "id": eng})))
    held = world.store.rows[(ORG, NS, "tracker")].items
    world.fleet.update(ready=False, runs=LINEAR_ISSUES_MIGRATION - 1)
    for change in (
        {"add_items": [{"type": "team", "id": eng, "include": ["issues"]}]},
        {"add_items": [{"type": "team", "id": ops}]},
    ):
        with pytest.raises(OverloadedError) as e:
            asyncio.run(app.handle_knowledge_source_update(_update(**change)))
        assert e.value.to_detail()["reason"] == "rollout_incomplete"
        assert world.store.rows[(ORG, NS, "tracker")].items == held


@pytest.mark.parametrize(("private", "words"), [(1, "1 private team"), (2, "2 private teams")])
def test_a_check_counts_the_private_teams_it_withholds(
    world: _World, tracker: FakeTracker, private: int, words: str
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(private):
        tracker.team(10 + n, f"SEC{n}", visibility="private")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "workspace"})))
    body = KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="tracker")
    out = asyncio.run(app.handle_knowledge_source_check(body))
    assert out.summary.endswith(f"; {words} withheld"), out.summary


def test_a_team_sent_again_by_key_replaces_its_held_item(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "team", "id": eng})))
    sent = {"type": "team", "key": "ENG", "include": ["issues", "documents"]}
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[sent])))
    # One item, resolved to its id: the held form is answered as replaced, not kept beside.
    narrowed = [{"type": "team", "id": eng, "include": ["issues", "documents"]}]
    assert world.store.rows[(ORG, NS, "tracker")].items == out.added == narrowed
    assert out.removed == [{"type": "team", "id": eng}]
    # Sent with no `include`, it reads the default data sets again.
    asyncio.run(
        app.handle_knowledge_source_update(_update(add_items=[{"type": "team", "id": eng}]))
    )
    assert world.store.rows[(ORG, NS, "tracker")].items == [{"type": "team", "id": eng}]


def test_a_workspace_sent_again_with_other_data_sets_replaces_the_held_one(
    world: _World, tracker: FakeTracker
) -> None:
    tracker.team(1, "ENG")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "workspace"})))
    sent = {"type": "workspace", "include": ["issues"]}
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[sent])))
    # One workspace, not a second one refused at the bound.
    assert world.store.rows[(ORG, NS, "tracker")].items == out.added == [sent]
    assert out.removed == [{"type": "workspace"}]


def test_only_an_unresolved_removed_team_key_says_to_remove_by_id(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add({"type": "team", "id": eng})))
    del tracker.teams[eng]  # deleted, or no longer seen by the key's account
    gone = [{"type": "team", "key": "ENG"}]
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(remove_items=gone)))
    assert raised.value.message.endswith(
        "; remove a source's own team by the id knowledge.source.list shows"
    )
    with pytest.raises(ValidationError) as raised:
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=gone)))
    assert raised.value.message.endswith("the credential's account must see it")
    # Removed by its id, it goes.
    removed = [{"type": "team", "id": eng}, {"type": "team", "id": tracker.team(2, "OPS")}]
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=removed[1:])))
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=removed[:1])))
    assert world.store.rows[(ORG, NS, "tracker")].items == removed[1:]


def _listed_sync() -> KnowledgeSourceSync:
    out = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    return out.sources[0].sync


def test_a_project_source_moved_to_a_team_keeps_no_project_entries(
    world: _World, tracker: FakeTracker
) -> None:
    """Fails when an update that replaces a source's projects with a team keeps their
    entries: no team turn moves them again, so the source reads behind in a project it no
    longer reads, and its listing names that project."""
    eng = tracker.team(1, "ENG")
    world.fleet["runs"] = LINEAR_ISSUES_MIGRATION
    # The add's probe reads one page of the project: it holds no document.
    page = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    found = {"data": {"project": {"id": PROJECT, "documents": page}}}
    tracker.answers["ProjectDocuments"] = httpx.Response(200, json=found)
    project = {"type": "project", "id": PROJECT}
    asyncio.run(app.handle_knowledge_source_add(_add(project)))
    lagging = "2026-01-01T00:00:00+00:00"
    entry = {"name": "", "health": "failing", "synced_through": lagging, "health_since": lagging}
    detail = {"status": "ok", "containers": {PROJECT: entry}, "containers_synced_through": lagging}
    world.store.states["tracker"] = {"state_value": "", "detail": json.dumps(detail)}
    assert _listed_sync().lagging_container == PROJECT
    team = {"type": "team", "id": eng}
    asyncio.run(
        app.handle_knowledge_source_update(_update(remove_items=[project], add_items=[team]))
    )
    kept = json.loads(world.store.states["tracker"]["detail"])
    assert not {"containers", "containers_synced_through"} & set(kept)
    shown = _listed_sync()
    assert (shown.containers, shown.containers_total, shown.lagging_container) == ([], 0, "")

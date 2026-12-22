"""The sync turn of a tracker source of team or workspace items
(server/knowledge/app/source_sync_linear_teams.py) over the in-memory registry and document
store of test_knowledge_source_sync and the API of `tests.unit.linear_fake`: what a turn
reads, writes, withholds, removes and retires, and where its streams resume. Every team,
issue and comment is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import httpx
import pytest

from server.auth.directory import ClassificationUnavailable
from server.core.secrets_at_rest import seal
from server.knowledge.app import document_state, source_sync, source_sync_linear_teams
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from tests.unit.linear_fake import ORG_ID, FakeTracker, at, uid
from tests.unit.test_knowledge_source_sync import _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

KEY = "lin_api_unit-test-key"
# A change after any stream's start: a stream's first comment stamp is the time it began.
LATER = "2099-01-01T00:00:00.000Z"


def _teams_source(*items: dict[str, Any]) -> KnowledgeSource:
    return dataclasses.replace(
        _source(),
        kind="linear",
        config={},
        items=list(items),
        credential_enc=seal("knowledge_sources.credential", KEY),
    )


def _team(team_id: str, **kw: Any) -> dict[str, Any]:
    return {"type": "team", "id": team_id, **kw}


@pytest.fixture
def tracker(world: _World, monkeypatch: pytest.MonkeyPatch) -> FakeTracker:
    fake = FakeTracker().install(monkeypatch)
    return fake


@pytest.fixture
def removals(monkeypatch: pytest.MonkeyPatch, world: _World) -> list[dict[str, Any]]:
    """Each privacy removal the turn asks for, which takes the documents out of the world."""
    calls: list[dict[str, Any]] = []

    async def _heads(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        return {u: HeadFacts(1, False, None, "-", "d", 1, {}, ()) for u in uris if u in world.docs}

    async def _remove(org: str, ns: str, uris: Any, **kw: Any) -> RemoveResult:
        calls.append({"uris": list(uris), **kw})
        for u in uris:
            world.docs.pop(u, None)
        return RemoveResult(removed=list(uris))

    monkeypatch.setattr(document_state, "head_facts", _heads)
    monkeypatch.setattr(source_sync_linear_teams.document_removals, "privacy_remove", _remove)
    return calls


def _sync() -> source_sync.PassResult:
    return asyncio.run(source_sync.run_sync())


def _uri(n: int) -> str:
    return kind.address(ORG_ID, "issue", uid(n))


def _teams(world: _World) -> dict[str, Any]:
    return _detail(world)[kind.TEAMS_STATE]


def _streams(world: _World) -> dict[str, Any]:
    return _detail(world)[kind.STREAMS_STATE]


def test_a_turn_writes_each_public_team_s_issues_with_their_comments_and_withholds_a_private_one(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    sec = tracker.team(3, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11, body="Seen on the main branch too.")
    tracker.issue(2, ops, updated=12)
    tracker.issue(3, sec, updated=13)
    world.sources = [_teams_source(_team(eng), _team(ops), _team(sec))]
    result = _sync()
    assert result.changed == 2 and result.failed == 0
    assert set(world.docs) == {_uri(1), _uri(2)}
    written = {inp.source_uri: inp for inp, _ in world.upserts}
    inp = written[_uri(1)]
    assert world.upserts[0][1] == SYNC_WORKER_ACTOR
    assert inp.title == "ENG-1 Issue 1"
    assert "Seen on the main branch too." in inp.content
    assert {"team:ENG", "state:In Progress", "label:bug", "priority:High"} <= set(inp.tags)
    assert inp.metadata["source_container"] == eng
    assert inp.metadata["source_comment_count"] == 1
    assert inp.metadata["source_revision"] == at(10)
    # Each author keyed by the tracker's user id, so the person erasure finds them.
    keys = set(world.turn_maps[_uri(1)].speaker_keys())
    assert {f"uid:linear:{uid(501)}", f"uid:linear:{uid(601)}"} <= keys
    # The private team's issues are never read.
    assert not any(sec in str(v) for v in tracker.ops("IssueStream"))
    assert uid(3) not in {v["id"] for v in tracker.ops("IssueComments")}
    teams = _teams(world)
    assert teams[sec]["status"] == "private_withheld" and teams[sec]["private"] == "1"
    # The first turn's full listing counts what the private team withholds.
    assert teams[sec]["withheld"] == "1"
    assert teams[eng]["status"] == "ok" and teams[eng]["documents"] == "1"
    assert teams[eng]["settled"] == "1"
    # Each team read whole joined the shared stream.
    assert set(_streams(world)) == {"teams"}


def test_an_unchanged_issue_is_not_fetched_again_and_a_changed_one_is(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    tracker.requests.clear()
    tracker.issues[uid(2)]["updatedAt"] = at(30)
    result = _sync()
    assert result.changed == 1
    assert [v["id"] for v in tracker.ops("IssueComments")] == [uid(2)]
    # The shared stream reads only what changed since its stamp.
    since = tracker.ops("IssueStream")[0]["filter"]["updatedAt"]["gt"]
    assert since == at(11)


def test_a_comment_that_leaves_its_issue_s_time_writes_the_issue_again(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    # A comment changed after the stream began; the issue's own time did not move.
    tracker.comment(1, 1, updated=0, body="A late answer.")
    tracker.comments[uid(1)][0]["updatedAt"] = LATER
    result = _sync()
    assert result.changed == 1
    assert "A late answer." in world.docs[_uri(1)]["content"]
    assert world.docs[_uri(1)]["metadata"]["source_revision"] == LATER
    # Fetched by id, the issue stream having nothing newer.
    assert {"id": {"in": [uid(1)]}} in [v["filter"] for v in tracker.ops("IssueStream")]
    tracker.requests.clear()
    assert _sync().changed == 0
    assert tracker.ops("IssueComments") == []


def test_a_team_turned_private_has_its_copies_removed_for_privacy(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    tracker.teams[ops]["visibility"] = "private"
    result = _sync()
    assert result.removed == 1 and set(world.docs) == {_uri(1)}
    (call,) = removals
    assert call["uris"] == [_uri(2)] and call["cause"] == "channel_change"
    assert call["decided"].mechanism == "scope_change"
    teams = _teams(world)
    assert teams[ops]["status"] == "private_withheld" and "settled" not in teams[ops]
    # Nothing is left to hand to the removal on the next turn.
    _sync()
    assert len(removals) == 1


def test_a_team_dropped_from_the_source_has_its_copies_retired(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    world.sources = [_teams_source(_team(eng))]
    result = _sync()
    assert result.removed == 1 and set(world.docs) == {_uri(1)}
    assert removals == []  # a restorable retirement, not a privacy removal
    deletes = [a for a in world.audits if a["event"] == "knowledge.delete"]
    assert len(deletes) == 1


def test_a_team_whose_data_sets_leave_out_issues_has_its_issue_copies_retired(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    world.sources = [_teams_source(_team(eng, include=["projects"]))]
    result = _sync()
    assert result.removed == 1 and world.docs == {}


@pytest.mark.parametrize(
    "change, retired",
    [
        ("deleted", True),
        ("trashed", True),
        ("moved_out", True),
        ("archived", False),
    ],
)
def test_an_issue_a_whole_listing_lacks_is_retired_once_its_lookup_says_gone(
    world: _World, tracker: FakeTracker, change: str, retired: bool
) -> None:
    eng = tracker.team(1, "ENG")
    elsewhere = tracker.team(2, "ELSE")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    issue = tracker.issues[uid(2)]
    if change == "deleted":
        del tracker.issues[uid(2)]
    elif change == "trashed":
        issue["trashed"] = True
    elif change == "moved_out":
        issue["team"] = {"id": elsewhere, "key": "ELSE", "name": "Team ELSE"}
    else:
        issue["archivedAt"] = at(20)
    asyncio.run(source_sync.source_ops.request_full_sync(world.sources[0]))
    result = _sync()
    assert (_uri(2) not in world.docs) is retired
    assert result.removed == (1 if retired else 0)
    assert _uri(1) in world.docs


def test_a_rate_limit_keeps_the_stream_where_it_stopped(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    limited = httpx.Response(429, json={"errors": [{"extensions": {"code": "RATELIMITED"}}]})

    def comments(request: httpx.Request) -> httpx.Response:
        if uid(1) in request.content.decode():
            return limited
        del tracker.answers["IssueComments"]
        try:
            return tracker.answer(request)
        finally:
            tracker.answers["IssueComments"] = comments

    tracker.answers["IssueComments"] = comments
    result = _sync()
    assert result.changed == 1 and _detail(world)["status"] == "rate_limited"
    own = _streams(world)[f"team:{eng}"]
    assert not own.get("stamp_issues")  # the run did not end: the stamp waits
    tracker.answers.clear()
    result = _sync()
    assert result.changed == 1 and set(world.docs) == {_uri(1), _uri(2)}
    assert set(_streams(world)) == {"teams"}


def test_a_workspace_source_reads_every_public_team(world: _World, tracker: FakeTracker) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    sec = tracker.team(3, "SEC", visibility="private")
    for n, team in ((1, eng), (2, ops), (3, sec)):
        tracker.issue(n, team, updated=10 + n)
    world.sources = [_teams_source({"type": "workspace"})]
    result = _sync()
    assert result.changed == 2 and set(world.docs) == {_uri(1), _uri(2)}
    assert tracker.ops("Teams")[0]["filter"] is None
    assert set(_streams(world)) == {"*"}


@pytest.mark.parametrize("restricted", [True, False, None])
def test_customer_requests_are_read_on_a_restricted_namespace_alone(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    restricted: bool | None,
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("customer_requests", 1, updated=10, customer={"name": "Acme"})
    world.sources = [_teams_source(_team(eng, include=["customer_requests"]))]

    async def _restricted(org: str, ns: str) -> bool:
        if restricted is None:
            raise ClassificationUnavailable("unread")
        return restricted

    monkeypatch.setattr(
        source_sync_linear_teams.namespace_classification, "is_restricted", _restricted
    )
    _sync()
    uri = kind.address(ORG_ID, "customer-request", uid(8001))
    assert (uri in world.docs) is (restricted is True)
    if restricted:
        assert world.docs[uri]["metadata"]["source_container"] == "customer_requests"
        assert "Acme" in world.docs[uri]["content"]
    if restricted is None:
        assert "classification_unread" in _detail(world)["error"]


def test_a_declassified_namespace_has_its_customer_requests_removed_for_privacy(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("customer_requests", 1, updated=10, customer={"name": "Acme"})
    world.sources = [_teams_source(_team(eng, include=["customer_requests"]))]
    restricted = [True]

    async def _restricted(org: str, ns: str) -> bool:
        return restricted[0]

    monkeypatch.setattr(
        source_sync_linear_teams.namespace_classification, "is_restricted", _restricted
    )
    _sync()
    restricted[0] = False
    _sync()
    assert world.docs == {}
    assert removals[0]["cause"] == "channel_change"


def test_a_team_source_s_turn_reads_no_project(world: _World, tracker: FakeTracker) -> None:
    eng = tracker.team(1, "ENG")
    world.sources = [_teams_source(_team(eng))]
    _sync()
    assert tracker.ops("ProjectDocuments") == []
    assert _detail(world)[kind.ORG_STATE] == ORG_ID

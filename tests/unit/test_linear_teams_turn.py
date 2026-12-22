"""The sync turn of a tracker source of team or workspace items
(server/knowledge/app/source_sync_linear_teams.py) over the in-memory registry and document
store of test_knowledge_source_sync and the API of `tests.unit.linear_fake`: what a turn
reads, writes, withholds, removes and retires, and where its streams resume. Every team,
issue and comment is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth.directory import ClassificationUnavailable
from server.clients import linear
from server.code.app.index.pass_budget import PassBudget
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    document_state,
    legal_holds,
    source_sync,
    source_sync_linear_teams,
)
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.legal_holds import HeldSet, held_set_of
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from tests.unit.clock_fake import ManualClock
from tests.unit.linear_fake import ORG_ID, FakeTracker, at, uid
from tests.unit.test_knowledge_source_sync import _detail, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

KEY = "lin_api_unit-test-key"
# The turn's clock (`clock`), a day past the tracker's stamps (`at`), and a change a day
# past that clock: after any stream's start, as a stream's first stamp is when it began.
NOW = datetime(2026, 1, 2, tzinfo=UTC)
LATER = source_sync.stamp_of(NOW + timedelta(days=1))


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
    async def _no_pause(seconds: float) -> None:
        return None

    monkeypatch.setattr(linear, "pause", _no_pause)
    return FakeTracker().install(monkeypatch)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The turn's clock, at `NOW` until a test moves it."""
    clock = ManualClock(t=NOW.timestamp())
    monkeypatch.setattr(
        source_sync_linear_teams, "utc_now", lambda: datetime.fromtimestamp(clock.t, UTC)
    )
    return clock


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
    world: _World, tracker: FakeTracker, clock: ManualClock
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
    if change == "trashed":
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


def _full(world: _World) -> None:
    asyncio.run(source_sync.source_ops.request_full_sync(world.sources[0]))


def _limited() -> httpx.Response:
    return httpx.Response(429, json={"errors": [{"extensions": {"code": "RATELIMITED"}}]})


def _once(tracker: FakeTracker, op: str, when: Any, answer: httpx.Response) -> None:
    """Answer the first request of `op` whose variables `when` holds with `answer`, and
    every other as the fake does."""
    left = [answer]

    def respond(request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content).get("variables") or {}
        if left and when(variables):
            return left.pop()
        return tracker.default(request)

    tracker.answers[op] = respond


def _restricted_as(monkeypatch: pytest.MonkeyPatch, answer: list[bool | None]) -> None:
    """The namespace's classification as `answer[0]` says: None is unreadable."""

    async def _restricted(org: str, ns: str) -> bool:
        if answer[0] is None:
            raise ClassificationUnavailable("unread")
        return answer[0]

    monkeypatch.setattr(
        source_sync_linear_teams.namespace_classification, "is_restricted", _restricted
    )


def test_a_workspace_writes_issues_projects_updates_and_documents_and_no_customer_request(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11, body="Seen on the main branch too.")
    tracker.issue(2, ops, updated=12)
    planner = {"id": uid(8001), "name": "Planner"}
    tracker.node("projects", 1, updated=13, name="Planner", description="Plans the joins.")
    tracker.node(
        "project_updates",
        2,
        updated=14,
        project=planner,
        health="atRisk",
        body="Behind by a week.",
        user={"displayName": "Ana", "app": False},
    )
    tracker.node("documents", 3, updated=15, title="Join notes", project=planner)
    tracker.node("customer_requests", 4, updated=16, customer={"name": "Acme"})
    world.sources = [_teams_source({"type": "workspace"})]
    result = _sync()
    project = kind.address(ORG_ID, "project", uid(8001))
    update = kind.address(ORG_ID, "project-update", uid(8002))
    document = "https://tracker.example.com/acme/documents/3"
    assert set(world.docs) == {_uri(1), _uri(2), project, update, document}
    assert (result.changed, result.failed) == (5, 0)
    assert "Seen on the main branch too." in world.docs[_uri(1)]["content"]
    assert "Plans the joins." in world.docs[project]["content"]
    assert "Behind by a week." in world.docs[update]["content"]
    assert "Health: at risk" in world.docs[update]["content"]
    assert world.docs[document]["metadata"]["source_container"] == "documents"


def test_an_archived_document_is_written_archived_and_a_trashed_one_is_left_out(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("documents", 1, updated=10, archivedAt=at(9))
    tracker.node("documents", 2, updated=11, trashed=True)
    world.sources = [_teams_source(_team(eng, include=["documents"]))]
    _sync()
    archived = "https://tracker.example.com/acme/documents/1"
    assert set(world.docs) == {archived}
    assert world.docs[archived]["metadata"]["source_status"] == "archived"


@pytest.mark.parametrize(
    "change, retired",
    [("moved_out", True), ("trashed", True), ("deleted", True), ("archived", False)],
)
def test_a_project_a_whole_listing_lacks_is_retired_once_a_scoped_lookup_lacks_it(
    world: _World, tracker: FakeTracker, change: str, retired: bool
) -> None:
    eng, elsewhere = tracker.team(1, "ENG"), tracker.team(2, "ELSE")
    kept = tracker.node("projects", 1, updated=10, teams=[eng])
    gone = tracker.node("projects", 2, updated=11, teams=[eng])
    world.sources = [_teams_source(_team(eng, include=["projects"]))]
    _sync()
    node = tracker.sets["projects"][gone]
    if change == "moved_out":
        node["teams"] = [elsewhere]  # no team of the source reaches it now
    elif change == "trashed":
        node["trashed"] = True
    elif change == "deleted":
        del tracker.sets["projects"][gone]
    else:
        node["archivedAt"] = at(20)
    _full(world)
    tracker.requests.clear()
    result = _sync()
    assert (kind.address(ORG_ID, "project", gone) not in world.docs) is retired
    assert kind.address(ORG_ID, "project", kept) in world.docs
    assert result.removed == (1 if retired else 0)
    # Looked up by its id and state alone, its content left unread.
    assert bool([v for v in tracker.ops("SetIds") if "id" in v["filter"]]) is retired
    assert not [v for v in tracker.ops("SetStream") if "id" in v["filter"]]


@pytest.mark.parametrize("later", [False, None])
def test_customer_requests_are_not_written_once_the_namespace_is_not_known_restricted(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    later: bool | None,
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("customer_requests", 1, updated=10, customer={"name": "Acme"})
    world.sources = [_teams_source(_team(eng, include=["customer_requests"]))]
    answer: list[bool | None] = [True]
    _restricted_as(monkeypatch, answer)
    _sync()
    first = kind.address(ORG_ID, "customer-request", uid(8001))
    assert first in world.docs
    # Declassified, or its classification unreadable; a new request appears upstream.
    answer[0] = later
    tracker.node("customer_requests", 2, updated=20, customer={"name": "Globex"})
    world.upserts.clear()
    _full(world)
    _sync()
    assert world.upserts == []
    assert kind.address(ORG_ID, "customer-request", uid(8002)) not in world.docs
    # A namespace no longer restricted has the copy removed; an unread one keeps it.
    assert (first in world.docs) is (later is None)


def test_a_team_whose_issues_the_key_no_longer_sees_is_taken_as_private(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    # Made private to accounts the key's is not among, or deleted: the tracker hides the
    # team and its issues alike.
    del tracker.teams[ops], tracker.issues[uid(2)]
    result = _sync()
    assert result.removed == 1 and set(world.docs) == {_uri(1)}
    (call,) = removals
    assert call["uris"] == [_uri(2)] and call["cause"] == "channel_change"
    team = _teams(world)[ops]
    assert (team["status"], team["private"]) == ("not_visible", "1")
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]
    # Known private, it is not asked about again.
    tracker.requests.clear()
    _sync()
    assert tracker.ops("IssueIds") == []


def test_a_team_the_listing_alone_lacks_keeps_its_copies_until_their_lookups_say_gone(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    del tracker.teams[ops]  # its issues are still seen
    tracker.requests.clear()
    assert _sync().removed == 0  # an incremental turn looks nothing up
    assert _uri(2) in world.docs and _teams(world)[ops]["status"] == "not_visible"
    assert [v["first"] for v in tracker.ops("IssueIds")] == [1]
    _full(world)
    assert _sync().removed == 0 and removals == []
    assert {_uri(1), _uri(2)} <= set(world.docs) and _teams(world)[ops]["private"] == ""
    # Once the lookup no longer finds the issue, the full listing retires it.
    tracker.issues[uid(2)]["trashed"] = True
    _full(world)
    assert _sync().removed == 1 and _uri(2) not in world.docs


def test_a_rate_limited_page_keeps_the_run_s_cursor(world: _World, tracker: FakeTracker) -> None:
    eng = tracker.team(1, "ENG")
    for n in range(1, 5):
        tracker.issue(n, eng, updated=10 + n)
    world.sources = [_teams_source(_team(eng))]
    tracker.page_size = 2
    _once(tracker, "IssueStream", lambda v: v.get("after") == "2", _limited())
    result = _sync()
    assert result.changed == 2 and _detail(world)["status"] == "rate_limited"
    assert _streams(world)[f"team:{eng}"]["cursor_issues"] == "2"
    tracker.requests.clear()
    result = _sync()
    # The next turn reads on from the page it could not read.
    assert tracker.ops("IssueStream")[0]["after"] == "2"
    assert result.changed == 2 and len(world.docs) == 4
    assert set(_streams(world)) == {"teams"}


def test_a_rate_limited_comment_page_keeps_the_comment_run_s_cursor(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    for n in range(1, 4):
        tracker.issue(n, eng, updated=10 + n)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    for n in range(1, 4):
        tracker.comment(n, n, updated=0, body=f"Late answer {n}.")
        tracker.comments[uid(n)][0]["updatedAt"] = f"2099-01-01T00:0{n}:00.000Z"
    tracker.page_size = 2
    _once(tracker, "CommentStream", lambda v: v.get("after") == "2", _limited())
    result = _sync()
    # The first page's issues are written before the second page is asked for.
    assert result.changed == 2 and _detail(world)["status"] == "rate_limited"
    assert _streams(world)["teams"]["cursor_comments"] == "2"
    tracker.requests.clear()
    assert _sync().changed == 1
    assert tracker.ops("CommentStream")[0]["after"] == "2"
    assert all(f"Late answer {n}." in world.docs[_uri(n)]["content"] for n in range(1, 4))


def test_a_listing_cut_by_the_pass_retires_for_the_teams_it_listed_whole(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    for n, team in ((1, eng), (2, eng), (3, ops), (4, ops)):
        tracker.issue(n, team, updated=10 + n)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    for n in (2, 4):
        tracker.issues[uid(n)]["trashed"] = True
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def ids(request: httpx.Request) -> httpx.Response:
        # The pass runs out while the second team is listed.
        cut[0] = cut[0] or ops in request.content.decode()
        return tracker.default(request)

    tracker.answers["IssueIds"] = ids
    _full(world)
    _sync()
    assert _uri(2) not in world.docs and _uri(4) in world.docs
    # The next full turn lists the team it could not settle first.
    cut[0] = False
    del tracker.answers["IssueIds"]
    tracker.requests.clear()
    _sync()
    assert tracker.ops("IssueIds")[0]["team"] == ops
    assert set(world.docs) == {_uri(1), _uri(3)}


def test_a_team_whose_issues_are_read_again_starts_its_own_stream(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    world.sources = [_teams_source(_team(eng, include=["projects"]), _team(ops))]
    _sync()
    assert _uri(1) not in world.docs and "settled" not in _teams(world)[eng]
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    # Its own stream from the start, not the shared one past the issue's change.
    assert _uri(1) in world.docs


def test_a_document_copy_nobody_can_search_is_written_again_not_retired(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("documents", 1, updated=10)
    world.sources = [_teams_source(_team(eng, include=["documents"]))]
    _sync()
    uri = "https://tracker.example.com/acme/documents/1"
    world.docs[uri]["chunks"] = False  # a write cut before its chunks
    world.upserts.clear()
    _full(world)
    result = _sync()
    assert [inp.source_uri for inp, _ in world.upserts] == [uri]
    assert result.removed == 0
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]


def test_an_incremental_turn_reads_only_the_copies_its_pages_name(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    every: list[Any] = []
    read_at: list[set[str]] = []
    original_every, original_at = world.every_copy, world.revisions_at

    async def _every(*a: Any, **kw: Any) -> Any:
        every.append(a)
        return await original_every(*a, **kw)

    async def _at(org: str, ns: str, tag: str, uris: Any) -> Any:
        read_at.append(set(uris))
        return await original_at(org, ns, tag, uris)

    monkeypatch.setattr(source_sync.store, "every_copy", _every)
    monkeypatch.setattr(source_sync.store, "revisions_at", _at)
    tracker.issues[uid(2)]["updatedAt"] = at(30)
    assert _sync().changed == 1
    assert every == [] and read_at == [{_uri(2)}]


def test_a_team_whose_id_listing_fails_retires_nothing_and_another_team_retires(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    for n, team in ((1, eng), (2, eng), (3, ops), (4, ops)):
        tracker.issue(n, team, updated=10 + n)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    for n in (2, 4):
        tracker.issues[uid(n)]["trashed"] = True
    _once(tracker, "IssueIds", lambda v: v["team"] == eng, httpx.Response(500))
    _full(world)
    result = _sync()
    assert _uri(2) in world.docs and _uri(4) not in world.docs
    assert result.removed == 1


def test_a_waiting_issue_holds_the_stream_s_stamp(world: _World, tracker: FakeTracker) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    stamp = _streams(world)["teams"]["stamp_issues"]
    tracker.issue(2, eng, updated=20)
    tracker.issue(3, eng, updated=21)
    _once(tracker, "IssueComments", lambda v: v["id"] == uid(2), httpx.Response(500))
    _sync()
    assert _uri(3) in world.docs and _uri(2) not in world.docs
    assert _streams(world)["teams"]["stamp_issues"] == stamp
    tracker.requests.clear()
    _sync()
    # Read again from the stamp the waiting issue held.
    assert tracker.ops("IssueStream")[0]["filter"]["updatedAt"]["gt"] == stamp


def test_an_issue_moved_between_the_source_s_teams_keeps_its_address(
    world: _World, tracker: FakeTracker
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    team = tracker.teams[ops]
    tracker.issues[uid(1)].update(
        team={k: team[k] for k in ("id", "key", "name", "visibility")},
        identifier="OPS-7",
        updatedAt=at(30),
    )
    result = _sync()
    assert (result.changed, result.removed) == (1, 0)
    assert set(world.docs) == {_uri(1)}
    assert world.docs[_uri(1)]["metadata"]["source_container"] == ops
    assert world.upserts[-1][0].title == "OPS-7 Issue 1"


def test_a_held_copy_of_a_removed_team_stays_until_its_hold_is_released(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    held: list[HeldSet] = [HeldSet({}, {_uri(2): (1,)}, {})]

    async def _held_set(org: str, ns: str) -> HeldSet:
        return held[0]

    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    world.sources = [_teams_source(_team(eng))]
    assert _sync().removed == 0
    assert _uri(2) in world.docs
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]
    held[0] = held_set_of([])
    assert _sync().removed == 1
    assert set(world.docs) == {_uri(1)}


@pytest.mark.parametrize("stop", ["rate_limited", "pass_bound", "credential"])
def test_a_declassified_namespace_s_customer_requests_go_on_a_turn_that_stops_early(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.node("customer_requests", 1, updated=10, customer={"name": "Acme"})
    world.sources = [_teams_source(_team(eng, include=["issues", "customer_requests"]))]
    answer: list[bool | None] = [True]
    _restricted_as(monkeypatch, answer)
    _sync()
    uri = kind.address(ORG_ID, "customer-request", uid(8001))
    assert uri in world.docs
    answer[0] = False
    if stop == "rate_limited":
        tracker.answers["Teams"] = _limited()
    elif stop == "pass_bound":
        cut = [False]
        monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

        def teams(request: httpx.Request) -> httpx.Response:
            cut[0] = True  # the pass runs out before the first stream
            return tracker.default(request)

        tracker.answers["Teams"] = teams
    else:
        world.sources = [dataclasses.replace(world.sources[0], credential_enc="")]
    tracker.requests.clear()
    _sync()
    assert uri not in world.docs
    (call,) = removals
    assert call["uris"] == [uri] and call["cause"] == "channel_change"
    assert tracker.ops("SetStream") == []
    # The set's stream starts over should the namespace be restricted again.
    assert _detail(world)[kind.SETS_STATE]["customer_requests"] == {}


def test_a_team_turned_private_has_what_only_it_reached_removed_for_privacy(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    shared = tracker.node("projects", 1, updated=10, teams=[eng, ops])
    own = tracker.node("projects", 2, updated=11, teams=[ops])
    world.sources = [
        _teams_source(_team(eng, include=["projects"]), _team(ops, include=["projects"]))
    ]
    _sync()
    shared_uri, own_uri = (kind.address(ORG_ID, "project", i) for i in (shared, own))
    assert {shared_uri, own_uri} <= set(world.docs)
    tracker.teams[ops]["visibility"] = "private"
    result = _sync()
    # Before any full listing: the project only the private team reached goes for privacy.
    assert own_uri not in world.docs and shared_uri in world.docs
    (call,) = removals
    assert call["uris"] == [own_uri] and call["cause"] == "channel_change"
    assert call["decided"].mechanism == "scope_change" and result.removed == 1
    assert "rescope" not in _teams(world)[ops]
    # Looked up once, by id and state alone: the next turn asks nothing by id.
    assert not [v for v in tracker.ops("SetStream") if "id" in v["filter"]]
    tracker.requests.clear()
    _sync()
    assert not [v for v in tracker.ops("SetIds") if "id" in v["filter"]]
    assert len(removals) == 1


def test_a_private_team_s_copies_go_a_slice_a_turn_the_held_ones_last(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source_sync_linear_teams, "TEAM_REMOVALS_PER_TURN", 2)
    eng = tracker.team(1, "ENG")
    for n in range(1, 6):
        tracker.issue(n, eng, updated=10 + n)
    world.sources = [_teams_source(_team(eng))]
    _sync()

    async def _held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {_uri(1): (1,)}, {})

    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    asked: list[list[str]] = []
    heads = document_state.head_facts

    async def _heads(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        asked.append(list(uris))
        return await heads(org, ns, uris)

    monkeypatch.setattr(document_state, "head_facts", _heads)
    tracker.teams[eng]["visibility"] = "private"
    world.address_reads.clear()
    for _ in range(3):
        _sync()
    assert [c["uris"] for c in removals] == [[_uri(2), _uri(3)], [_uri(4), _uri(5)], [_uri(1)]]
    # A turn reads a page of addresses twice its removals, and their heads, never the
    # whole team's; the held copy goes last within its page.
    assert world.address_reads and set(world.address_reads) == {4}
    assert asked[0] == [_uri(2), _uri(3), _uri(4), _uri(1)]
    assert all(len(a) <= 4 for a in asked)


def _move(tracker: FakeTracker, n: int, team_id: str, **kw: Any) -> None:
    team = tracker.teams[team_id]
    tracker.issues[uid(n)].update(team={k: team[k] for k in ("id", "key", "name")}, **kw)


@pytest.mark.parametrize("named", [True, False])
def test_an_issue_moved_into_a_private_team_is_removed_for_privacy_by_the_next_turn(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    clock: ManualClock,
    named: bool,
) -> None:
    eng = tracker.team(1, "ENG")
    sec = tracker.team(3, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng), *([_team(sec)] if named else []))]
    _sync()
    # Into a private team the source names, or one it does not: either way the issue
    # leaves the streams of the teams the source reads.
    _move(tracker, 2, sec, updatedAt=LATER)
    result = _sync()
    assert result.removed == 1 and set(world.docs) == {_uri(1)}
    (call,) = removals
    assert call["uris"] == [_uri(2)] and call["cause"] == "channel_change"
    assert call["decided"].mechanism == "scope_change"
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]
    # The moves stream reads every team but the one the source reads.
    moves = tracker.ops("IssueTeams")
    assert moves and all(v["filter"]["team"] == {"id": {"nin": [eng]}} for v in moves)
    assert _teams(world)[eng]["documents"] == "1"


@pytest.mark.parametrize("seen", [True, False])
def test_a_full_listing_hands_an_issue_its_lookup_finds_private_or_not_at_all_to_the_removal(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]], seen: bool
) -> None:
    eng = tracker.team(1, "ENG")
    sec = tracker.team(3, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    if seen:
        _move(tracker, 2, sec)  # before the moves stream began: no stream shows it
    else:
        # Moved into a team the key cannot open, or deleted: the tracker answers alike.
        del tracker.issues[uid(2)]
    assert _sync().removed == 0
    _full(world)
    result = _sync()
    assert result.removed == 1 and set(world.docs) == {_uri(1)}
    (call,) = removals
    assert call["uris"] == [_uri(2)] and call["cause"] == "channel_change"
    # Removed for privacy, not retired with a record that could restore it.
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]


@pytest.mark.parametrize("change", ["unlisted", "dropped"])
def test_a_private_team_s_removal_goes_on_once_the_listing_or_the_source_leaves_it_out(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    monkeypatch.setattr(source_sync_linear_teams, "TEAM_REMOVALS_PER_TURN", 1)
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    for n in (2, 3, 4):
        tracker.issue(n, ops, updated=10 + n)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    tracker.teams[ops]["visibility"] = "private"
    _sync()
    assert [c["uris"] for c in removals] == [[_uri(2)]]
    if change == "unlisted":
        del tracker.teams[ops]  # the key's account leaves the team
    else:
        world.sources = [_teams_source(_team(eng))]  # an admin removes the team item
    _sync()
    _sync()
    assert [c["uris"] for c in removals] == [[_uri(2)], [_uri(3)], [_uri(4)]]
    assert set(world.docs) == {_uri(1)}
    assert not [a for a in world.audits if a["event"] == "knowledge.delete"]
    # With none left, a team the source no longer names leaves its state.
    _sync()
    teams = _teams(world)
    if change == "unlisted":
        assert (teams[ops]["status"], teams[ops]["private"]) == ("not_visible", "1")
    else:
        assert ops not in teams


def test_a_lookup_by_id_reads_every_page_before_it_removes(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]]
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    shared = [tracker.node("projects", n, updated=10 + n, teams=[eng, ops]) for n in (1, 2)]
    own = tracker.node("projects", 3, updated=13, teams=[ops])
    world.sources = [
        _teams_source(_team(eng, include=["projects"]), _team(ops, include=["projects"]))
    ]
    _sync()
    tracker.teams[ops]["visibility"] = "private"
    tracker.page_size = 1  # one node an answer, and a cursor while more are left
    _sync()
    assert [c["uris"] for c in removals] == [[kind.address(ORG_ID, "project", own)]]
    assert all(kind.address(ORG_ID, "project", i) in world.docs for i in shared)


@pytest.mark.parametrize("stop", ["credential", "rate_limited"])
def test_a_full_turn_the_tracker_stops_reads_no_copy(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    every: list[Any] = []
    original = world.every_copy

    async def _every(*a: Any, **kw: Any) -> Any:
        every.append(a)
        return await original(*a, **kw)

    monkeypatch.setattr(source_sync.store, "every_copy", _every)
    if stop == "credential":
        world.sources = [dataclasses.replace(world.sources[0], credential_enc="")]
    else:
        tracker.answers["Teams"] = _limited()
    _full(world)
    _sync()
    assert every == []
    assert _detail(world)["status"] in ("credential_invalid", "rate_limited")


@pytest.mark.parametrize("answer", ["failed", "rate_limited"])
def test_a_team_whose_issue_page_cannot_be_read_is_not_taken_as_private(
    world: _World, tracker: FakeTracker, removals: list[dict[str, Any]], answer: str
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, ops, updated=11)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    del tracker.teams[ops], tracker.issues[uid(2)]
    tracker.answers["IssueIds"] = httpx.Response(500) if answer == "failed" else _limited()
    tracker.requests.clear()
    _sync()
    # A failed read decides nothing: the team stays public, and its copies stay.
    team = _teams(world)[ops]
    assert (team["status"], team["private"]) == ("not_visible", "")
    assert removals == [] and {_uri(1), _uri(2)} <= set(world.docs)
    if answer == "rate_limited":
        assert _detail(world)["status"] == "rate_limited"
        assert tracker.ops("IssueStream") == []  # the turn stopped there
    # Read once the tracker answers, the team is taken as private.
    del tracker.answers["IssueIds"]
    assert _sync().removed == 1 and _uri(2) not in world.docs
    assert _teams(world)[ops]["private"] == "1"


def test_a_moved_issue_whose_removal_cannot_be_decided_holds_the_moves_stamp(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng = tracker.team(1, "ENG")
    sec = tracker.team(3, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    stamp = _detail(world)[kind.MOVES_STATE]["stamp"]
    _move(tracker, 2, sec, updatedAt=LATER)
    heads = document_state.head_facts

    async def _unread(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        raise RuntimeError("heads unread")

    monkeypatch.setattr(document_state, "head_facts", _unread)
    clock.advance(3600)  # a stamp free to move would move past the move
    _sync()
    assert _uri(2) in world.docs and removals == []
    assert _detail(world)[kind.MOVES_STATE]["stamp"] == stamp
    monkeypatch.setattr(document_state, "head_facts", heads)
    tracker.requests.clear()
    assert _sync().removed == 1 and _uri(2) not in world.docs
    assert tracker.ops("IssueTeams")[0]["filter"]["updatedAt"]["gt"] == stamp


def test_copies_a_hold_keeps_cost_one_page_of_addresses_a_turn(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(source_sync_linear_teams, "TEAM_REMOVALS_PER_TURN", 1)
    eng = tracker.team(1, "ENG")
    for n in range(1, 6):
        tracker.issue(n, eng, updated=10 + n)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    deferred: list[str] = []

    async def _held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({world.sources[0].name: (1,)}, {}, {})  # the whole source is held

    async def _deferred(org: str, ns: str, *, source_name: str) -> set[str]:
        return set(deferred)

    async def _heads(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        return {u: HeadFacts(1, False, None, "-", "d", 1, {}, ()) for u in uris if u in world.docs}

    async def _remove(org: str, ns: str, uris: Any, **kw: Any) -> RemoveResult:
        deferred.extend(uris)
        return RemoveResult(deferred=list(uris))

    removals = source_sync_linear_teams.document_removals
    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    monkeypatch.setattr(removals, "deferred_uris", _deferred)
    monkeypatch.setattr(removals, "privacy_remove", _remove)
    monkeypatch.setattr(document_state, "head_facts", _heads)
    tracker.teams[eng]["visibility"] = "private"
    world.address_reads.clear()
    for _ in range(8):
        _sync()
    # Each copy deferred once, one page of two addresses read a turn: a page whose every
    # copy is deferred moves the next turn on, and the end starts over.
    assert deferred == [_uri(n) for n in range(1, 6)]
    assert world.address_reads == [2] * 8
    assert all(_uri(n) in world.docs for n in range(1, 6))
    world.address_reads.clear()
    for _ in range(3):
        _sync()
    assert world.address_reads == [2] * 3 and len(deferred) == 5


def test_a_turn_that_cannot_read_the_classification_looks_up_no_customer_request(
    world: _World,
    tracker: FakeTracker,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    include = ["issues", "customer_requests"]
    tracker.node("customer_requests", 1, updated=10, customer={"name": "Acme"}, teams=[ops])
    world.sources = [_teams_source(_team(eng, include=include), _team(ops, include=include))]
    answer: list[bool | None] = [True]
    _restricted_as(monkeypatch, answer)
    _sync()
    uri = kind.address(ORG_ID, "customer-request", uid(8001))
    assert uri in world.docs
    tracker.teams[ops]["visibility"] = "private"
    answer[0] = None
    tracker.requests.clear()
    _sync()
    # Neither read nor looked up: the copy waits for a turn that reads them.
    assert tracker.ops("SetStream") == [] and tracker.ops("SetIds") == []
    assert uri in world.docs and removals == []
    assert _teams(world)[ops].get("rescope") == "1"
    answer[0] = True
    _sync()
    # Only the team turned private reached it: it goes to the privacy removal.
    assert uri not in world.docs and [c["uris"] for c in removals] == [[uri]]
    assert "rescope" not in _teams(world)[ops]


APP = '{"client_id": "app-client-id", "client_secret": "app-client-secret"}'


def _app_source(*items: dict[str, Any]) -> KnowledgeSource:
    """A team source whose credential is an app's client id and secret."""
    sealed = seal("knowledge_sources.credential", APP)
    return dataclasses.replace(_teams_source(*items), credential_enc=sealed)


def test_an_app_s_token_is_minted_once_across_turns_and_sent_as_a_bearer(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_app_source(_team(eng))]
    _sync()
    tracker.issues[uid(1)]["updatedAt"] = at(30)
    result = _sync()
    assert result.changed == 1 and _detail(world)["status"] == "ok"
    assert tracker.mints == 1
    assert {r["authorization"] for r in tracker.requests} == {"Bearer app-token-1"}


def test_a_refused_mint_ends_the_turn_with_the_credential_invalid(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.mint_status = 401
    world.sources = [_app_source(_team(eng))]
    result = _sync()
    detail = _detail(world)
    assert detail["status"] == "credential_invalid" and result.changed == 0
    assert tracker.requests == [] and world.docs == {}
    assert "app-client-secret" not in str(detail)

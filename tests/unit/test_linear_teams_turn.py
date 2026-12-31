"""The sync turn of a tracker source of team or workspace items
(server/knowledge/app/source_sync_linear_teams.py) over the in-memory registry and document
store of test_knowledge_source_sync and the API of `tests.unit.linear_fake`: what a turn
reads, writes, withholds, removes and retires, and where its streams resume. Every team,
issue and comment is made up here."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth.directory import ClassificationUnavailable
from server.clients import linear
from server.code.app.index.pass_budget import PassBudget
from server.core import background, instances
from server.core.errors import (
    ChecksRequiredError,
    ErasureUnfinished,
    LegalHoldError,
    ValidationError,
)
from server.core.fresh import Fresh, FreshUnavailable
from server.core.hashing import sha256_text
from server.core.secrets_at_rest import seal
from server.knowledge.app import (
    document_state,
    legal_holds,
    source_push,
    source_sync,
    source_sync_connected,
    source_sync_linear_teams,
    source_sync_mirror,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain import access_list, failures
from server.knowledge.domain import source_passes as passes
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, held_set_of
from server.knowledge.domain.sources import (
    ISSUE_EVENTS_MIGRATION,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    mirror_uri,
)
from server.knowledge.store import source_rules as rules_store
from server.live.app import broker, fresh
from server.memory.domain.provenance import pipeline_actor
from server.settings import settings
from tests.fixtures.live.registrations import reach
from tests.unit.clock_fake import ManualClock
from tests.unit.linear_fake import ORG_ID, FakeTracker, at, uid
from tests.unit.test_knowledge_source_sync import NS, ORG, _detail, _source, _World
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


def test_a_changed_issue_s_history_is_read_once_and_written_after_its_comments(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    tracker.comment(1, 1, updated=11, body="Seen on the main branch too.")
    tracker.change(1, minute=12, fromState={"name": "Todo"}, toState={"name": "In Progress"})
    tracker.change(1, minute=13, by=2, toAssignee={"displayName": "Bo"}, toTitle="Renamed")
    world.sources = [_teams_source(_team(eng))]
    _sync()
    # The newest history page comes with the first comment page: one query an issue.
    assert sorted(v["id"] for v in _history_asked(tracker)) == [uid(1), uid(2)]
    assert tracker.ops("IssueHistory") == []
    content = world.docs[_uri(1)]["content"]
    # The default fields: the title change is not shown.
    assert content.endswith(
        "History\n\n"
        "Person 1 changed status at 2026-01-01T00:12:00Z: Todo → In Progress\n\n"
        "Person 2 changed assignee at 2026-01-01T00:13:00Z: (none) → Bo"
    )
    turns = world.turn_maps[_uri(1)].turns
    assert [t.turn_kind for t in turns] == ["", "", "event", "event"]
    assert f"uid:linear:{uid(502)}" in world.turn_maps[_uri(1)].speaker_keys()
    # Only a changed issue's history is read again.
    tracker.requests.clear()
    tracker.issues[uid(2)]["updatedAt"] = at(30)
    _sync()
    assert [v["id"] for v in _history_asked(tracker)] == [uid(2)]


def _history_asked(tracker: FakeTracker) -> list[dict[str, Any]]:
    """The comment pages that asked for their issue's newest history page."""
    return [v for v in tracker.ops("IssueComments") if v.get("history")]


def test_a_long_history_is_read_a_page_of_ids_at_a_time(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_issue_events_max", 500)
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(600):
        tracker.change(1, minute=20 + n, toState={"name": f"S{n}"})
    world.sources = [_teams_source(_team(eng))]
    _sync()
    # The first 50 with the comments, then 250 a query.
    assert len(_history_asked(tracker)) == 1
    assert [v["after"] for v in tracker.ops("IssueHistory")] == ["50", "300", "550"]
    assert tracker.ops("IssueHistoryOldest") == []
    content = world.docs[_uri(1)]["content"]
    assert "→ S0\n\n100 changes between 2026-01-01 and 2026-01-01 are not included." in content
    assert content.count(" changed status at ") == 500


def test_a_history_past_its_read_bound_reads_its_oldest_page_once_and_says_more_than(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(linear, "HISTORY_NODES_MAX", 500)
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(850):
        tracker.change(1, minute=20 + n, toState={"name": f"S{n}"})
    world.sources = [_teams_source(_team(eng))]
    _sync()
    # The last page before the bound asks only the nodes left under it.
    assert [v["first"] for v in tracker.ops("IssueHistory")] == [linear.ID_PAGE_SIZE, 200]
    assert [v["last"] for v in tracker.ops("IssueHistoryOldest")] == [linear.ID_PAGE_SIZE]
    content = world.docs[_uri(1)]["content"]
    # The first change leads, then the latest 499: of the 750 read, 250 are left out, and
    # the 100 between the pages were never read.
    assert content.split("History\n\n", 1)[1].startswith(
        "Person 1 changed status at 2026-01-01T00:20:00Z: (none) → S0\n\n"
        "More than 250 changes between 2026-01-01 and 2026-01-01 are not included."
    )


def test_an_oldest_page_that_reaches_the_newest_read_counts_the_history_whole(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(linear, "HISTORY_NODES_MAX", 500)
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(700):
        tracker.change(1, minute=20 + n, toState={"name": f"S{n}"})
    world.sources = [_teams_source(_team(eng))]
    _sync()
    assert len(tracker.ops("IssueHistoryOldest")) == 1
    content = world.docs[_uri(1)]["content"]
    # The newest 500 and the oldest 250 share 50 nodes: all 700 were read and counted.
    assert "→ S0\n\n200 changes between 2026-01-01 and 2026-01-01 are not included." in content


def test_folded_changes_are_counted_once_their_issue_is_written(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write that failed adds its issue's folded changes to their metric, which
    the write that succeeds on a later turn adds again."""
    folded: list[int] = []
    monkeypatch.setattr(source_sync_linear_teams, "record_issue_events_folded", folded.append)
    monkeypatch.setattr(settings, "knowledge_issue_events_max", 10)
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(12):
        tracker.change(1, minute=20 + n, toState={"name": f"S{n}"})
    world.sources = [_teams_source(_team(eng))]

    async def _waits(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        raise RuntimeError("the store did not answer")

    with monkeypatch.context() as m:
        m.setattr(source_sync_linear_teams.native_write, "write_native", _waits)
        _sync()
    assert folded == [] and _uri(1) not in world.docs
    _sync()
    assert folded == [2]


def test_an_issue_an_unfinished_erasure_holds_back_waits_as_a_dependency_s_failure(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]

    async def _waits(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        raise ErasureUnfinished(
            "A document write waits for an unfinished erasure that may reach it",
            whole_namespace=True,
        )

    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", _waits)
    _sync()
    [[_revision, passes, reason]] = _detail(world)["file_waits"].values()
    assert (passes, reason) == (1, failures.ERASURE_WAIT)
    assert failures.reason_class(reason) == "dependency"
    assert _uri(1) not in world.docs


@pytest.mark.parametrize("store_down", [False, True])
def test_an_issue_the_object_store_fails_to_write_waits_on_the_store_check(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, store_down: bool
) -> None:
    """Fails when the write records its own class (`write_failed:ObjectStoreError`), which
    names no dependency: the issue is then charged at once as its own failure, and the
    store is never asked."""
    from server.core.object_store import ObjectStoreError
    from server.knowledge.app import dependency_checks

    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_teams_source(_team(eng))]
    asked: list[str] = []

    async def down(dep: str, **_: Any) -> bool:
        asked.append(dep)
        return store_down

    async def failed(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        raise ObjectStoreError("object store write failed (ServiceUnavailable)", operation="write")

    monkeypatch.setattr(dependency_checks, "down", down)
    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", failed)
    _sync()
    detail = _detail(world)
    assert asked == ["store"] and _uri(1) not in world.docs
    if store_down:
        # Held, not charged: the issue is listed again once the store answers.
        assert detail.get("file_waits", {}) == {}
        assert detail["status"] == "dependency_hold"
        assert detail["dependency_hold"]["dependency"] == "store"
    else:
        [[_revision, passes, reason]] = detail["file_waits"].values()
        assert (passes, reason) == (1, "write_failed:BackendUnavailableError")
        assert failures.reason_class(reason) == "dependency"


@pytest.mark.parametrize("off", ["gate", "no_fields"])
def test_no_history_is_read_before_the_gate_or_for_no_fields(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.change(1, minute=12, toState={"name": "Done"})
    source = _teams_source(_team(eng))
    if off == "gate":
        fleet_at = instances.fleet_at_cached

        async def below(migration: int) -> bool:
            return migration != ISSUE_EVENTS_MIGRATION and await fleet_at(migration)

        monkeypatch.setattr(instances, "fleet_at_cached", below)
    else:
        source = dataclasses.replace(source, kind_options={"issue_event_fields": []})
    world.sources = [source]
    _sync()
    assert _history_asked(tracker) == [] and tracker.ops("IssueHistory") == []
    assert "History" not in world.docs[_uri(1)]["content"]


def test_a_rate_limited_history_writes_nothing_of_the_issue_and_retires_nothing(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    for n in range(60):
        tracker.change(1, minute=12 + n, toState={"name": f"S{n}"})
    world.sources = [_teams_source(_team(eng))]
    _once(tracker, "IssueHistory", lambda v: True, _limited())
    result = _sync()
    assert result.changed == 0 and _detail(world)["status"] == "rate_limited"
    assert world.docs == {}
    tracker.answers.clear()
    assert _sync().changed == 1
    assert "→ S0" in world.docs[_uri(1)]["content"]


def test_a_changed_list_of_history_fields_writes_each_unchanged_issue_again(
    world: _World, tracker: FakeTracker
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.change(1, minute=12, fromState={"name": "Todo"}, toState={"name": "Done"})
    tracker.change(1, minute=13, toTitle="Renamed")
    source = _teams_source(_team(eng))
    world.sources = [source]
    _sync()
    assert world.docs[_uri(1)]["metadata"]["source_revision"] == at(10)
    assert "changed title" not in world.docs[_uri(1)]["content"]
    # The list changes and the issue does not: the next turn lists every id and writes it.
    fields = ["status", "title"]
    digest = kind.history_digest(fields)
    world.sources = [dataclasses.replace(source, kind_options={"issue_event_fields": fields})]
    tracker.requests.clear()
    assert _sync().changed == 1
    assert tracker.ops("IssueIds")
    doc = world.docs[_uri(1)]
    assert doc["metadata"]["source_revision"] == f"{at(10)}#{digest}"
    assert "Person 1 changed title at 2026-01-01T00:13:00Z: (none) → Renamed" in doc["content"]
    assert _detail(world)[source_sync_linear_teams.HISTORY_DIGEST] == digest
    # Recorded once listed whole: the turn after lists nothing again.
    tracker.requests.clear()
    assert _sync().changed == 0
    assert tracker.ops("IssueIds") == [] and tracker.ops("IssueComments") == []
    # Back to the default, the issue is written under its plain revision.
    world.sources = [source]
    assert _sync().changed == 1
    assert world.docs[_uri(1)]["metadata"]["source_revision"] == at(10)
    assert _detail(world)[source_sync_linear_teams.HISTORY_DIGEST] == ""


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


def test_a_team_the_source_gains_after_its_listing_ended_goes_on_with_that_listing(
    world: _World, tracker: FakeTracker
) -> None:
    """Fails when a team added after the source's listing ended leaves that listing shown
    as complete while the team's own stream reads its issues, none of which it counts, or
    when the team's issues begin a listing of their own in its place, which would end as
    the source's last complete listing with that team's issues alone."""
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    tracker.issue(3, ops, updated=12)
    tracker.issue(4, ops, updated=13)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    finished = passes.ListingProgress.of(_detail(world))
    assert finished is not None and finished.ended_at and finished.base_done == 2
    # The new team's own stream stops at a rate limit, its newest issue written.
    world.sources = [_teams_source(_team(eng), _team(ops))]
    limited = httpx.Response(429, json={"errors": [{"extensions": {"code": "RATELIMITED"}}]})

    def comments(request: httpx.Request) -> httpx.Response:
        if uid(3) in request.content.decode():
            return limited
        del tracker.answers["IssueComments"]
        try:
            return tracker.answer(request)
        finally:
            tracker.answers["IssueComments"] = comments

    tracker.answers["IssueComments"] = comments
    _sync()
    grown = passes.ListingProgress.of(_detail(world))
    assert grown is not None and (grown.started_at, grown.ended_at) == (finished.started_at, "")
    assert grown.base_done > finished.base_done
    assert passes.kind_progress(world.sources[0], _detail(world)) == passes.KindProgress(1, 2)
    tracker.answers.clear()
    _sync()
    done = passes.ListingProgress.of(_detail(world))
    assert done is not None and done.ended_at and done.started_at == finished.started_at
    assert done.base_done > grown.base_done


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
    eng, ops, web = tracker.team(1, "ENG"), tracker.team(2, "OPS"), tracker.team(3, "WEB")
    for n, team in ((1, eng), (2, eng), (3, ops), (4, ops)):
        tracker.issue(n, team, updated=10 + n)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    # Moved to a public team the source does not read: no stream of its teams shows them,
    # and a full listing's lookup finds them gone.
    moved = {k: tracker.teams[web][k] for k in ("id", "key", "name", "visibility")}
    for n in (2, 4):
        tracker.issues[uid(n)]["team"] = moved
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


# Trashed and archived issues.


@pytest.fixture
def decided(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The mechanism of each removal record the turn's retirements write."""
    mechanisms: list[str] = []
    real = source_sync_linear_teams.document_removals.decided_for

    def _decided(src: KnowledgeSource, mechanism: str, **kw: Any) -> Any:
        mechanisms.append(mechanism)
        return real(src, mechanism, **kw)  # type: ignore[arg-type]  # a known mechanism

    monkeypatch.setattr(source_sync_linear_teams.document_removals, "decided_for", _decided)
    monkeypatch.setattr(source_sync.document_removals, "decided_for", _decided)
    return mechanisms


def test_a_trashed_issue_a_stream_shows_is_retired_by_its_lookup_and_comes_back_restored(
    world: _World, tracker: FakeTracker, decided: list[str]
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    tracker.issues[uid(2)].update(trashed=True, updatedAt=at(30))
    result = _sync()  # incremental: no full listing
    assert result.removed == 1 and _uri(2) not in world.docs and decided == ["lookup"]
    tracker.issues[uid(2)].update(trashed=False, updatedAt=at(40))
    assert _sync().changed == 1 and _uri(2) in world.docs


def test_a_held_trashed_copy_stays_and_the_next_full_listing_defers_its_retirement(
    world: _World, tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()

    async def _held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {_uri(2): (1,)}, {})

    deleting = writes.handle_knowledge_delete

    async def _delete(inp: Any, **kw: Any) -> Any:
        if inp.source_uri == _uri(2):  # the store keeps a held document
            raise LegalHoldError("held", held_count=1)
        return await deleting(inp, **kw)

    deferred: list[tuple[list[str], str]] = []

    async def _defer(org: str, ns: str, docs: Any, **kw: Any) -> int:
        deferred.append((list(docs), kw["cause"]))
        return len(docs)

    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    monkeypatch.setattr(writes, "handle_knowledge_delete", _delete)
    monkeypatch.setattr(source_sync.document_removals, "defer_restorable", _defer)
    tracker.issues[uid(2)].update(trashed=True, updatedAt=at(30))
    assert _sync().removed == 0 and _uri(2) in world.docs  # the store keeps it
    _full(world)
    result = _sync()
    assert (result.removed, result.deferred) == (0, 1) and _uri(2) in world.docs
    assert deferred == [([_uri(2)], "store_retired")]


@pytest.mark.parametrize("archived", ["keep", "retire"])
def test_an_archived_issue_a_stream_shows_follows_the_source_s_choice(
    world: _World, tracker: FakeTracker, decided: list[str], archived: str
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [
        dataclasses.replace(_teams_source(_team(eng)), kind_options={"archived": archived})
    ]
    _sync()
    tracker.issues[uid(2)].update(archivedAt=at(29), updatedAt=at(30))
    result = _sync()
    if archived == "retire":
        assert result.removed == 1 and _uri(2) not in world.docs and decided == ["rule"]
    else:
        assert result.removed == 0
        assert world.docs[_uri(2)]["metadata"]["source_status"] == "archived"


def test_a_full_listing_retires_an_archived_issue_by_the_source_s_rule(
    world: _World, tracker: FakeTracker, decided: list[str]
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [
        dataclasses.replace(_teams_source(_team(eng)), kind_options={"archived": "retire"})
    ]
    _sync()
    tracker.issues[uid(1)]["archivedAt"] = at(20)  # its time unchanged: no stream shows it
    assert _sync().removed == 0
    _full(world)
    assert _sync().removed == 1 and set(world.docs) == {_uri(2)}
    # Decided by the source's rule, not by the listing ("lookup" is a moved copy's).
    assert "rule" in decided and "listing" not in decided


# The comment reconcile.


def test_a_deleted_comment_leaves_its_issue_at_the_team_s_reconcile(
    world: _World, tracker: FakeTracker, clock: ManualClock
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11, body="Keep this one.")
    tracker.comment(1, 2, updated=12, body="Deleted later.")
    tracker.issue(2, eng, updated=13)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    started = _teams(world)[eng]["reconciled_at"]
    assert started == NOW.isoformat()  # the period starts at the first turn
    del tracker.comments[uid(1)][1]  # moves neither the issue nor the comment stream
    tracker.requests.clear()
    _sync()
    assert tracker.ops("CommentIds") == []  # not due
    assert "Deleted later." in world.docs[_uri(1)]["content"]
    clock.t += timedelta(days=7).total_seconds()
    _sync()
    assert "Deleted later." not in world.docs[_uri(1)]["content"]
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 1
    # Only the issue whose count differs is fetched again.
    assert [v["id"] for v in tracker.ops("IssueComments")] == [uid(1)]
    assert _teams(world)[eng]["reconciled_at"] == (NOW + timedelta(days=7)).isoformat()


def test_a_team_s_reconcile_is_due_the_set_number_of_days_after_the_last(
    world: _World,
    tracker: FakeTracker,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a team's comment reconcile is due on another day than
    `knowledge_source_linear_comment_reconcile_days` after its last one."""
    monkeypatch.setattr(settings, "knowledge_source_linear_comment_reconcile_days", 2)
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del tracker.comments[uid(1)][0]
    tracker.requests.clear()
    clock.t += timedelta(days=1).total_seconds()
    _sync()
    assert tracker.ops("CommentIds") == []  # not due
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 1
    clock.t += timedelta(days=1).total_seconds()
    _sync()
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 0
    assert _teams(world)[eng]["reconciled_at"] == (NOW + timedelta(days=2)).isoformat()


def test_a_failed_comment_listing_leaves_the_team_due(
    world: _World, tracker: FakeTracker, clock: ManualClock
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del tracker.comments[uid(1)][0]
    clock.t += timedelta(days=8).total_seconds()
    _once(tracker, "CommentIds", lambda v: True, httpx.Response(500))
    _sync()
    assert _teams(world)[eng]["reconciled_at"] == NOW.isoformat()
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 1
    _sync()
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 0
    assert _teams(world)[eng]["reconciled_at"] == (NOW + timedelta(days=8)).isoformat()


def test_a_reconcile_whose_refetch_cannot_be_read_leaves_the_team_due(
    world: _World, tracker: FakeTracker, clock: ManualClock
) -> None:
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del tracker.comments[uid(1)][0]
    clock.t += timedelta(days=8).total_seconds()
    _once(
        tracker, "IssueStream", lambda v: "in" in (v["filter"].get("id") or {}), httpx.Response(500)
    )
    _sync()
    assert _teams(world)[eng]["reconciled_at"] == NOW.isoformat()
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 1
    _sync()
    assert world.docs[_uri(1)]["metadata"]["source_comment_count"] == 0
    assert _teams(world)[eng]["reconciled_at"] == (NOW + timedelta(days=8)).isoformat()


def _listed_issues(tracker: FakeTracker) -> list[list[str]]:
    """The issues each comment id listing named."""
    return [v["filter"]["issue"]["id"]["in"] for v in tracker.ops("CommentIds")]


def _comment_teams(tracker: FakeTracker) -> list[str]:
    """The team of each comment id listing's issues."""
    return [tracker.issues[ids[0]]["team"]["id"] for ids in _listed_issues(tracker)]


def test_a_team_the_pass_ends_in_goes_behind_the_other_due_teams(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, ops = tracker.team(1, "ENG"), tracker.team(2, "OPS")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    tracker.comment(1, 2, updated=12)
    tracker.issue(2, ops, updated=13)
    tracker.comment(2, 3, updated=14)
    world.sources = [_teams_source(_team(eng), _team(ops))]
    _sync()
    clock.t += timedelta(days=8).total_seconds()
    tracker.page_size = 1  # a team's comments take more than one page
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def ids(request: httpx.Request) -> httpx.Response:
        cut[0] = True  # the pass runs out within the first due team's listing
        return tracker.default(request)

    tracker.answers["CommentIds"] = ids
    tracker.requests.clear()
    _sync()
    [first] = set(_comment_teams(tracker))
    assert _teams(world)[first]["reconciled_at"] == NOW.isoformat()
    cut[0] = False
    del tracker.answers["CommentIds"]
    tracker.requests.clear()
    _sync()
    listed = _comment_teams(tracker)
    assert listed[0] != first and set(listed) == {eng, ops}
    later = (NOW + timedelta(days=8)).isoformat()
    assert all(_teams(world)[t]["reconciled_at"] == later for t in (eng, ops))
    assert "reconcile_cut" not in _teams(world)[first]


def test_a_team_s_reconcile_the_pass_ends_in_resumes_after_its_last_whole_slice(
    world: _World, tracker: FakeTracker, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng = tracker.team(1, "ENG")
    for n in (1, 2, 3):
        tracker.issue(n, eng, updated=10 + n)
        tracker.comment(n, n, updated=20 + n, body=f"Deleted later {n}.")
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del tracker.comments[uid(1)][0], tracker.comments[uid(3)][0]
    clock.t += timedelta(days=8).total_seconds()
    monkeypatch.setattr(linear, "ID_PAGE_SIZE", 1)  # a slice of one issue
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def ids(request: httpx.Request) -> httpx.Response:
        cut[0] = len(tracker.ops("CommentIds")) == 2  # the pass ends in the second slice
        return tracker.default(request)

    tracker.answers["CommentIds"] = ids
    tracker.requests.clear()
    afters: list[str] = []
    addresses_in = source_sync_linear_teams.store.addresses_in

    async def _addresses_in(*a: Any, after: str = "", **kw: Any) -> list[str]:
        afters.append(after)
        return await addresses_in(*a, after=after, **kw)

    monkeypatch.setattr(source_sync_linear_teams.store, "addresses_in", _addresses_in)
    _sync()
    assert _listed_issues(tracker) == [[uid(1)], [uid(2)]]
    assert afters == ["", _uri(1)]  # a slice at a time: none read past the cut
    assert "Deleted later 1." not in world.docs[_uri(1)]["content"]
    assert "Deleted later 3." in world.docs[_uri(3)]["content"]
    entry = _teams(world)[eng]
    assert entry["reconcile_after"] == _uri(2) and entry["reconciled_at"] == NOW.isoformat()
    cut[0] = False
    del tracker.answers["CommentIds"]
    tracker.requests.clear()
    afters.clear()
    _sync()
    # The team's copies are read from past the cut, once: the read looks one address past
    # the slice and finds none.
    assert afters == [_uri(2)]
    assert _listed_issues(tracker) == [[uid(3)]]  # the slices done are not listed again
    assert "Deleted later 3." not in world.docs[_uri(3)]["content"]
    entry = _teams(world)[eng]
    assert entry["reconciled_at"] == (NOW + timedelta(days=8)).isoformat()
    assert "reconcile_after" not in entry and "reconcile_cut" not in entry


@pytest.mark.parametrize("full", [False, True])
def test_a_reconcile_the_pass_ends_with_its_last_slice_is_done(
    world: _World,
    tracker: FakeTracker,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    full: bool,
) -> None:
    """Fails when a team whose last slice the pass ends with is marked cut and stays due,
    so a later turn spends a pass on a reconcile that finds nothing: slices from the read
    of every copy (a full turn) and slices read a slice at a time alike."""
    eng = tracker.team(1, "ENG")
    for n in (1, 2):
        tracker.issue(n, eng, updated=10 + n)
        tracker.comment(n, n, updated=20 + n, body=f"Deleted later {n}.")
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del tracker.comments[uid(1)][0]
    clock.t += timedelta(days=8).total_seconds()
    monkeypatch.setattr(linear, "ID_PAGE_SIZE", 1)  # a slice of one issue
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def ids(request: httpx.Request) -> httpx.Response:
        # The pass ends with the last slice, whose counts all match.
        cut[0] = len(tracker.ops("CommentIds")) == 2
        return tracker.default(request)

    tracker.answers["CommentIds"] = ids
    if full:
        _full(world)
    tracker.requests.clear()
    _sync()
    assert _listed_issues(tracker) == [[uid(1)], [uid(2)]]
    assert "Deleted later 1." not in world.docs[_uri(1)]["content"]
    entry = _teams(world)[eng]
    assert entry["reconciled_at"] == (NOW + timedelta(days=8)).isoformat()
    assert "reconcile_after" not in entry and "reconcile_cut" not in entry


# Private teams.


MIRROR = "acl-" + "c" * 24
MEMBERS = {"private_teams": {"access": "members"}}


class _Lists:
    """What a turn of a source in the mirror rewrites of its copies' lists, and the starts
    its listing rows carry."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.written: list[dict[str, access_list.AccessList]] = []
        self.unwritten: set[str] = set()
        self.listings: list[datetime] = []
        # Whether every process reads a list's origin, so team lists name their team; None
        # for a fleet that cannot be read.
        self.origins: bool | None = False
        # The lists of heads committed under the Postgres authority and not yet published,
        # by address.
        self.committed: dict[str, str] = {}

    async def record_listing(
        self, org: str, namespace: str, source_id: str, name: str, started: datetime
    ) -> None:
        assert namespace == MIRROR
        self.listings.append(started)

    async def write_lists(self, src: KnowledgeSource, lists: dict[str, Any]) -> set[str]:
        assert src.mirror == MIRROR
        self.written.append(dict(lists))
        if not self.unwritten:
            for uri, acl in lists.items():
                self.world.docs[uri]["access_json"] = access_list.to_json(acl)
        return set(self.unwritten)


@pytest.fixture
def lists(world: _World, monkeypatch: pytest.MonkeyPatch, draw_scope: Any) -> _Lists:
    """The lists the turn writes, applied to the world's copies, and its listing rows; a
    direct turn draws on the test's upstream budget (`draw_scope`)."""
    found = _Lists(world)
    mirror = source_sync_linear_teams.source_sync_mirror
    monkeypatch.setattr(mirror, "write_lists", found.write_lists)
    monkeypatch.setattr(mirror.mirror_store, "record_listing", found.record_listing)

    async def _committed(org: str, namespace: str, uris: Any) -> dict[str, str]:
        assert namespace == MIRROR
        return {u: found.committed[u] for u in uris if u in found.committed}

    monkeypatch.setattr(source_sync_linear_teams.documents, "committed_lists", _committed)
    fleet = source_sync_linear_teams.instances.fleet_state_cached

    async def _fleet_state(migration: int) -> bool | None:
        if migration == access_list.LIST_ORIGIN_MIGRATION:
            return found.origins
        return await fleet(migration)

    monkeypatch.setattr(source_sync_linear_teams.instances, "fleet_state_cached", _fleet_state)
    return found


def _mirrored(*items: dict[str, Any]) -> KnowledgeSource:
    return dataclasses.replace(
        _teams_source(*items), access="mirrored", kind_options=MEMBERS, mirror=MIRROR
    )


def _turn(world: _World) -> source_sync.TurnResult:
    """One team turn of the source, from the state the last one left."""
    src = world.sources[0]
    now = time.monotonic()
    run = source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=100)
    state = world.states.get("mirror-state", {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        result = asyncio.run(source_sync_linear_teams.turn(src, state, run))
    detail = {**json.loads(state.get("detail") or "{}"), **result.kind_state}
    world.states["mirror-state"] = {"detail": json.dumps(detail)}
    return result


def _bound(n: int) -> str:
    return mirror_uri(_uri(n), _mirrored().source_id)


def _list(world: _World, n: int) -> access_list.AccessList:
    return access_list.from_json(world.docs[_bound(n)]["access_json"])


def _listed_in_full(world: _World) -> None:
    """Record a full listing as done now, as a pass does, so the next turns are not full."""
    state = world.states["mirror-state"]
    detail = {**json.loads(state["detail"]), "full_listed_at": datetime.now(UTC).isoformat()}
    state["detail"] = json.dumps(detail)


def test_a_source_in_the_mirror_keeps_each_private_team_s_issues_for_its_members(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    member = tracker.member(sec, 1)
    tracker.member(sec, 2, active=False)  # a disabled account admits no one
    world.sources = [_mirrored(_team(eng), _team(sec))]
    result = _turn(world)
    assert result.status == "ok" and len(lists.listings) == 1
    assert set(world.docs) == {_bound(1), _bound(2)}
    assert all(world.docs[u]["namespace"] == MIRROR for u in world.docs)
    assert _list(world, 1) == access_list.AccessList(anyone=True)
    assert _list(world, 2) == access_list.AccessList(emails=(member,))
    teams = result.kind_state[kind.TEAMS_STATE]
    assert teams[sec]["status"] == kind.TEAM_OK and teams[sec]["acl_state"] == "ok"
    assert "acl_state" not in teams[eng]


def test_a_team_s_copies_name_their_team_as_origin_once_every_process_reads_it(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    """Fails when a team's list names its team while an older build, which reads a list
    holding the key as unread, still runs, or when the mark's first turn does not write
    the lists again without embedding."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    member = tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    assert _list(world, 1).origin == _list(world, 2).origin == ""
    upserts = len(world.upserts)
    lists.origins = True
    _turn(world)
    assert len(world.upserts) == upserts  # no new embedding
    assert _list(world, 1) == access_list.AccessList(
        anyone=True, origin=kind.team_origin(ORG_ID, eng)
    )
    assert _list(world, 2) == access_list.AccessList(
        emails=(member,), origin=kind.team_origin(ORG_ID, sec)
    )
    assert kind.team_origin(ORG_ID, sec) == f"linear://{ORG_ID}/team/{sec}"


def test_a_fleet_that_cannot_be_read_keeps_each_stored_origin(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    """Fails when a failed fleet read rewrites every team copy's list without its origin,
    or a list rewritten for a member who left meanwhile drops it."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    lists.origins = True
    _turn(world)
    written = len(lists.written)
    lists.origins = None
    _turn(world)
    assert len(lists.written) == written
    tracker.members[sec] = []
    stays = tracker.member(sec, 3)
    _turn(world)
    origin = kind.team_origin(ORG_ID, sec)
    assert lists.written[-1] == {_bound(2): access_list.AccessList(emails=(stays,), origin=origin)}
    assert _list(world, 1).origin == kind.team_origin(ORG_ID, eng)


def test_a_fleet_that_cannot_be_read_keeps_the_origin_of_an_unpublished_list(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    """Fails when a failed fleet read takes a copy's origin from its ClickHouse row, which
    lacks one its newest commit holds, and so writes its list again without it, or names
    the team on a list that holds no origin."""
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, eng, updated=11)
    world.sources = [_mirrored(_team(eng))]
    _turn(world)
    origin = kind.team_origin(ORG_ID, eng)
    committed = access_list.AccessList(anyone=True, origin=origin)
    lists.committed[_bound(1)] = access_list.to_json(committed)
    written = len(lists.written)
    lists.origins = None
    _turn(world)
    assert len(lists.written) == written
    assert _list(world, 1).origin == _list(world, 2).origin == ""


def test_a_member_who_leaves_is_dropped_from_the_list_without_writing_the_issue_again(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    upserts = len(world.upserts)
    tracker.members[sec] = []
    stays = tracker.member(sec, 3)
    _turn(world)
    assert len(world.upserts) == upserts  # no new embedding
    assert lists.written[-1] == {_bound(2): access_list.AccessList(emails=(stays,))}
    assert _list(world, 2).emails == (stays,) and len(lists.listings) == 2


def test_a_turn_cut_in_its_streams_drops_who_left_and_admits_no_one_new(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn whose streams did not run to their end widens a list or writes
    the listing row: an issue they did not reach may have left the team its copy names."""
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    leaves, stays = tracker.member(sec, 1), tracker.member(sec, 2)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    tracker.members[sec] = [m for m in tracker.members[sec] if m["email"] != leaves]
    joins = tracker.member(sec, 3)
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def comments(request: httpx.Request) -> httpx.Response:
        cut[0] = True  # the pass ends before the issue stream
        return tracker.default(request)

    tracker.answers["CommentStream"] = comments
    result = _turn(world)
    assert result.cut and _list(world, 2).emails == (stays,) and len(lists.listings) == 1
    cut[0] = False
    del tracker.answers["CommentStream"]
    result = _turn(world)
    assert not result.cut and set(_list(world, 2).emails) == {stays, joins}
    assert len(lists.listings) == 2


@pytest.mark.parametrize("ending", ["cut", "failed"])
@pytest.mark.parametrize("left", ["public", "private"])
def test_an_issue_moved_into_a_private_team_its_stream_did_not_reach_holds_the_listing_back(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    left: str,
) -> None:
    """Fails when a turn whose shared issue stream the pass cut, or whose page failed,
    writes the listing row: the moves stream reads none of the teams the shared stream
    reads, so the copy of an issue moved between two of them keeps the list of the team
    it left until the shared stream reaches it."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    ops = tracker.team(3, "OPS", visibility="private")
    tracker.issue(1, eng if left == "public" else ops, updated=10)
    tracker.member(ops, 1)
    in_sec = tracker.member(sec, 2)
    world.sources = [_mirrored(_team(eng), _team(sec), _team(ops))]
    _turn(world)
    before = _list(world, 1)
    _move(tracker, 1, sec, updatedAt=LATER)
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def comments(request: httpx.Request) -> httpx.Response:
        cut[0] = True  # the pass ends before the issue stream
        return tracker.default(request)

    op, answer = (
        ("CommentStream", comments) if ending == "cut" else ("IssueStream", httpx.Response(500))
    )
    tracker.answers[op] = answer
    result = _turn(world)
    assert result.cut if ending == "cut" else result.status == "failed"
    assert _list(world, 1) == before and len(lists.listings) == 1  # the first turn's
    cut[0] = False
    del tracker.answers[op]
    _turn(world)
    assert _list(world, 1) == access_list.AccessList(emails=(in_sec,))
    assert len(lists.listings) == 2


def _cut_in_own_stream(
    tracker: FakeTracker, team_id: str, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], None]:
    """The pass ends on the second page a turn reads of `team_id`'s own issue stream, so
    each turn writes the issue of one page; the answer starts the count again, and is
    called before each turn."""
    cut, pages = [False], [0]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def issues(request: httpx.Request) -> httpx.Response:
        team = json.loads(request.content)["variables"]["filter"].get("team") or {}
        if team.get("id") == {"in": [team_id]}:
            pages[0] += 1
            cut[0] = cut[0] or pages[0] == 2
        return tracker.default(request)

    def next_turn() -> None:
        cut[0], pages[0] = False, 0

    tracker.answers["IssueStream"] = issues
    return next_turn


def test_a_team_s_first_stream_over_several_passes_holds_back_no_listing_row(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the own stream of a team added to the source, which reads all its issues
    and may take many passes, keeps the listing row from landing: once the row is stale,
    every copy of the source admits nobody, the other teams' among them."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    ops = tracker.team(3, "OPS", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    for n in (3, 4, 5):
        tracker.issue(n, ops, updated=10 + n)
    in_sec, in_ops = tracker.member(sec, 1), tracker.member(ops, 2)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    world.sources = [_mirrored(_team(eng), _team(sec), _team(ops))]  # an admin adds a team
    tracker.page_size = 1  # one of its issues a page
    next_turn = _cut_in_own_stream(tracker, ops, monkeypatch)
    for turn, written in ((2, {5}), (3, {4, 5})):
        next_turn()
        tracker.requests.clear()
        result = _turn(world)
        assert result.cut and len(lists.listings) == turn
        assert {n for n in (3, 4, 5) if _bound(n) in world.docs} == written
        # The moves stream reads every team but those the shared stream reads.
        moves = tracker.ops("IssueTeams")
        assert moves and all(v["filter"]["team"] == {"id": {"nin": [eng, sec]}} for v in moves)
    assert _list(world, 1) == access_list.AccessList(anyone=True)
    assert _list(world, 2).emails == (in_sec,) and _list(world, 5).emails == (in_ops,)
    next_turn()
    result = _turn(world)  # its last page: the team joins the shared stream
    assert len(lists.listings) == 4 and _list(world, 3).emails == (in_ops,)
    assert result.kind_state[kind.TEAMS_STATE][ops]["settled"] == "1"


def test_an_issue_moved_into_a_team_whose_first_stream_goes_on_leaves_by_the_moves_stream(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    removals: list[dict[str, Any]],
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy of an issue moved into a private team whose own stream has not
    ended keeps the list of the team it left while the listing row lands: the moves stream
    reads that team, so the copy goes to the privacy removal, and the team's streams write
    it back for its members."""
    eng, ops = tracker.team(1, "ENG"), tracker.team(3, "OPS", visibility="private")
    tracker.issue(1, eng, updated=10)
    for n in (3, 4):
        tracker.issue(n, ops, updated=10 + n)
    in_ops = tracker.member(ops, 2)
    world.sources = [_mirrored(_team(eng))]
    _turn(world)
    world.sources = [_mirrored(_team(eng), _team(ops))]
    tracker.page_size = 1
    next_turn = _cut_in_own_stream(tracker, ops, monkeypatch)
    assert _turn(world).cut and _list(world, 1) == access_list.AccessList(anyone=True)
    _move(tracker, 1, ops, updatedAt=LATER)  # past the run its own stream is in
    next_turn()
    result = _turn(world)
    assert result.cut and len(lists.listings) == 3
    (call,) = removals
    assert call["uris"] == [_bound(1)] and _bound(1) not in world.docs
    for _ in range(2):  # its stream ends, then the shared stream reads the issue
        next_turn()
        _turn(world)
    assert _list(world, 1).emails == (in_ops,) and len(lists.listings) == 5
    assert world.docs[_bound(1)]["metadata"]["source_container"] == ops


def test_a_copy_a_full_listing_finds_behind_its_issue_takes_no_wider_list(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    """Fails when a copy the listing found older than its issue, which the turn could not
    fetch again, takes its team's wider list: the issue may have left the team."""
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    stays = tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    world.docs[_bound(2)]["metadata"]["source_revision"] = at(5)  # a change no stream showed
    tracker.member(sec, 2)
    _once(
        tracker, "IssueStream", lambda v: "in" in (v["filter"].get("id") or {}), httpx.Response(500)
    )
    state = world.states["mirror-state"]
    state["detail"] = json.dumps({**json.loads(state["detail"]), "full": True})
    result = _turn(world)
    assert result.full and _list(world, 2).emails == (stays,)


@pytest.mark.parametrize("refusal", ["held", "given_up"])
def test_a_copy_whose_issue_moved_into_a_private_team_and_was_not_written_is_removed(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    """Fails when the copy of an issue moved into a private team the source reads keeps
    the list of the public team it left because its write was held for checks or given
    up: later turns skip that revision, so no list refresh would narrow it."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    assert _list(world, 1) == access_list.AccessList(anyone=True)
    _move(tracker, 1, sec, updatedAt=LATER)

    async def _refused(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        if refusal == "held":
            held = HeldDocument(doc.source_uri, "billing", 2, "missing", 0, 0, 0, "0" * 64)
            raise ChecksRequiredError([held])
        raise ValidationError("refused", code="TOO_LARGE")

    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", _refused)
    result = _turn(world)
    (call,) = removals
    assert call["uris"] == [_bound(1)] and call["cause"] == "channel_change"
    assert _bound(1) not in world.docs and len(lists.listings) == 2
    assert not any(_bound(1) in written for written in lists.written)
    assert result.kind_state[kind.TEAMS_STATE][eng]["documents"] == "0"
    _turn(world)  # the revision is skipped from here on, and no copy is left to widen
    assert _bound(1) not in world.docs and len(removals) == 1


def test_a_write_that_meets_mirror_readiness_not_green_ends_the_turn(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readiness that turns not green in a connected source's commit guard
    (`connected_accounts.NotServing`, a ValidationError) is no refusal of the issue: the
    turn ends on it, which the pass reads as a wait (`source_sync._sync_turn`), with
    nothing given up."""
    from server.knowledge.app import connected_accounts

    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    world.sources = [_mirrored(_team(eng))]

    async def _not_serving(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        raise connected_accounts.NotServing()

    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", _not_serving)
    with pytest.raises(connected_accounts.NotServing):
        _turn(world)
    assert _bound(1) not in world.docs


def test_a_moved_issue_whose_write_waits_is_removed_and_the_retry_writes_it_back(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    removals: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copy of an issue moved into a private team keeps the list of the
    public team it left while its write waits: a retry may fail for many turns, so the
    copy goes at once, and the write that succeeds puts the issue back for the members."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    member = tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    _move(tracker, 1, sec, updatedAt=LATER)

    async def _waits(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        raise RuntimeError("the store did not answer")

    with monkeypatch.context() as m:
        m.setattr(source_sync_linear_teams.native_write, "write_native", _waits)
        _turn(world)
    (call,) = removals
    assert call["uris"] == [_bound(1)] and _bound(1) not in world.docs
    _turn(world)
    assert _list(world, 1) == access_list.AccessList(emails=(member,))
    assert world.docs[_bound(1)]["metadata"]["source_container"] == sec


@pytest.mark.parametrize("into", ["outside", "read"])
def test_a_moved_issue_whose_privacy_removal_is_left_admits_nobody_until_it_goes(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    removals: list[dict[str, Any]],
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    into: str,
) -> None:
    """Fails when the copy of an issue moved into a private team keeps the list of the
    public team it left because its privacy removal could not read the holds: the turn's
    streams ran to their end, so the listing row lands, and the copy would admit the old
    team's readers for as long as the holds stay unread."""
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    ops = tracker.team(3, "OPS", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    assert _list(world, 1) == access_list.AccessList(anyone=True)
    # Out of the teams the source reads (the moves stream), or into one it reads whose
    # write is held for checks (the shared stream).
    _move(tracker, 1, ops if into == "outside" else sec, updatedAt=LATER)

    async def _held_for_checks(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        held = HeldDocument(doc.source_uri, "billing", 2, "missing", 0, 0, 0, "0" * 64)
        raise ChecksRequiredError([held])

    async def _unread(org: str, ns: str) -> HeldSet:
        raise HoldsUnreadable("holds unread")

    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", _held_for_checks)
    with monkeypatch.context() as m:
        m.setattr(legal_holds, "held_set", _unread)
        _turn(world)
    assert removals == [] and _list(world, 1) == access_list.UNREAD
    assert len(lists.listings) == 2  # the source's other copies stay readable
    _turn(world)  # the holds are read again
    (call,) = removals
    assert call["uris"] == [_bound(1)] and _bound(1) not in world.docs


@pytest.mark.parametrize("into", ["outside", "read"])
def test_a_moved_copy_a_hold_defers_admits_no_one_who_joins_the_team_it_left(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    into: str,
) -> None:
    """Fails when the copy of an issue moved out of a private team, whose privacy removal
    a hold deferred, takes that team's wider list on a later turn: no stream shows the
    issue again, so only the deferral tells that the list may be a team's it left."""
    sec, ops = (tracker.team(n, key, visibility="private") for n, key in ((2, "SEC"), (3, "OPS")))
    tracker.issue(1, sec, updated=10)
    stays = tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec), *([_team(ops)] if into == "read" else []))]
    _turn(world)
    _listed_in_full(world)  # a full listing would find the copy behind its issue
    # Out of the teams the source reads (the moves stream), or into one it reads whose
    # write is held for checks (the shared stream).
    _move(tracker, 1, ops, updatedAt=LATER)
    deferred: set[str] = set()

    async def _held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {_bound(1): (1,)}, {})

    async def _deferred(org: str, ns: str, *, source_name: str) -> set[str]:
        return set(deferred)

    async def _heads(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        return {u: HeadFacts(1, False, None, "-", "d", 1, {}, ()) for u in uris if u in world.docs}

    async def _defer(org: str, ns: str, uris: Any, **kw: Any) -> RemoveResult:
        deferred.update(uris)
        return RemoveResult(deferred=list(uris))

    async def _held_for_checks(src: KnowledgeSource, doc: Any, **kw: Any) -> str:
        held = HeldDocument(doc.source_uri, "billing", 2, "missing", 0, 0, 0, "0" * 64)
        raise ChecksRequiredError([held])

    removals = source_sync_linear_teams.document_removals
    monkeypatch.setattr(legal_holds, "held_set", _held_set)
    monkeypatch.setattr(removals, "deferred_uris", _deferred)
    monkeypatch.setattr(removals, "privacy_remove", _defer)
    monkeypatch.setattr(document_state, "head_facts", _heads)
    monkeypatch.setattr(source_sync_linear_teams.native_write, "write_native", _held_for_checks)
    clock.t += timedelta(days=2).total_seconds()  # past the move: later streams skip it
    _turn(world)
    assert deferred == {_bound(1)} and _list(world, 1).emails == (stays,)
    tracker.member(sec, 2)  # joins the team the issue left
    result = _turn(world)
    assert result.status == "ok" and len(lists.listings) == 3
    assert _list(world, 1).emails == (stays,)


def test_a_turn_that_cannot_read_the_deferrals_widens_no_list(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn whose read of the deferred removals failed widens a list: any
    copy may be one a hold deferred, whose list may be a team's its issue left."""
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    stays = tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    _listed_in_full(world)
    joins = tracker.member(sec, 2)

    async def _unread(org: str, ns: str, *, source_name: str) -> set[str]:
        raise RuntimeError("the store did not answer")

    with monkeypatch.context() as m:
        m.setattr(source_sync_linear_teams.document_removals, "deferred_uris", _unread)
        _turn(world)
    assert _list(world, 2).emails == (stays,)
    _turn(world)  # the deferrals are read again
    assert set(_list(world, 2).emails) == {stays, joins}


@pytest.mark.parametrize("ending", ["cut", "failed"])
def test_a_comment_reconcile_cut_or_failed_after_the_streams_still_records_the_listing(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    """Fails when a comment reconcile the pass cuts, or whose page fails, keeps the
    listing row from landing: it changes no list, and a team whose reconcile spans
    several passes would leave every copy of the source unread once the row is stale."""
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    tracker.comment(2, 1, updated=12)
    tracker.comment(2, 2, updated=13)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    clock.t += timedelta(days=8).total_seconds()  # the team's reconcile is due
    tracker.page_size = 1  # its comments take more than one page
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def ids(request: httpx.Request) -> httpx.Response:
        if ending == "failed":
            return httpx.Response(500)
        cut[0] = True  # the pass runs out within the team's comment listing
        return tracker.default(request)

    tracker.answers["CommentIds"] = ids
    result = _turn(world)
    assert tracker.ops("CommentIds")
    assert result.cut if ending == "cut" else result.status == "failed"
    assert len(lists.listings) == 2


def test_a_list_left_unwritten_fails_the_turn_and_vouches_for_nothing(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    _turn(world)
    tracker.members[sec] = []
    tracker.member(sec, 3)
    lists.unwritten = {"busy"}
    result = _turn(world)
    assert result.status == "failed" and len(lists.listings) == 1  # the first turn's
    assert "written next turn" in result.error


@pytest.mark.parametrize("failure", ["unread", "members_over_limit"])
def test_members_that_cannot_be_read_admit_nobody_and_fail_no_turn(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    tracker.member(sec, 1)
    tracker.member(sec, 2)
    if failure == "unread":
        tracker.answers["TeamMembers"] = httpx.Response(500)
    else:
        monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    result = _turn(world)
    assert result.status == "ok"
    assert result.kind_state[kind.TEAMS_STATE][sec]["acl_state"] == failure
    assert _list(world, 2) == access_list.UNREAD
    assert _list(world, 1) == access_list.AccessList(anyone=True)


def test_a_rate_limited_member_read_ends_the_turn(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    tracker.answers["TeamMembers"] = _limited()
    world.sources = [_mirrored(_team(sec))]
    result = _turn(world)
    assert result.status == "rate_limited" and world.docs == {} and lists.listings == []


def test_a_pass_that_ends_while_members_are_read_keeps_the_next_team_s_lists(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a team the member reads did not reach has its copies' lists taken to
    unread, or when the turn vouches for them."""
    sec, ops = (
        tracker.team(2, "SEC", visibility="private"),
        tracker.team(3, "OPS", visibility="private"),
    )
    tracker.issue(2, sec, updated=11)
    tracker.issue(3, ops, updated=12)
    tracker.member(sec, 1)
    tracker.member(ops, 2)
    world.sources = [_mirrored(_team(sec), _team(ops))]
    _turn(world)
    written = len(lists.written)
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def members(request: httpx.Request) -> httpx.Response:
        cut[0] = True  # the pass runs out while the first team's members are read
        return tracker.default(request)

    tracker.answers["TeamMembers"] = members
    tracker.requests.clear()
    result = _turn(world)
    assert len(tracker.ops("TeamMembers")) == 1  # the next team waits for the next turn
    assert result.cut and len(lists.listings) == 1 and len(lists.written) == written
    assert _list(world, 2).emails and _list(world, 3).emails  # no list taken to unread
    assert result.kind_state["lists_cursor"] == ops


def _members_spent_after_one_team(tracker: FakeTracker, monkeypatch: pytest.MonkeyPatch) -> None:
    """The member reads' share of each turn spent once it read one team's members."""
    real = PassBudget.phase

    class _Spent:
        def __init__(self) -> None:
            self.asked = len(tracker.ops("TeamMembers"))

        def exhausted(self) -> bool:
            return len(tracker.ops("TeamMembers")) > self.asked

    def _phase(self: PassBudget, share_left: float) -> Any:
        if share_left == source_sync_linear_teams.source_sync_mirror.MEMBERS_SHARE_LEFT:
            return _Spent()
        return real(self, share_left)

    monkeypatch.setattr(PassBudget, "phase", _phase)


def test_member_reads_past_their_share_go_on_next_turn_and_the_cycle_vouches_from_its_start(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn reads every private team's members whatever its share, or when
    the listing vouches for lists a turn did not read: a team the reads did not reach
    keeps its copies' lists, its issues written that turn admit nobody, the next turn
    reads it first, and the turn that ends the cycle vouches from the cycle's start."""
    sec, ops = (
        tracker.team(2, "SEC", visibility="private"),
        tracker.team(3, "OPS", visibility="private"),
    )
    tracker.issue(2, sec, updated=11)
    tracker.issue(3, ops, updated=12)
    in_sec, in_ops = tracker.member(sec, 1), tracker.member(ops, 2)
    world.sources = [_mirrored(_team(sec), _team(ops))]
    _members_spent_after_one_team(tracker, monkeypatch)
    first = _turn(world)
    assert [v["id"] for v in tracker.ops("TeamMembers")] == [sec]
    assert first.status == "ok" and lists.listings == []
    assert _list(world, 2).emails == (in_sec,) and _list(world, 3) == access_list.UNREAD
    assert first.kind_state["lists_cursor"] == ops
    tracker.requests.clear()
    second = _turn(world)
    assert [v["id"] for v in tracker.ops("TeamMembers")] == [ops]
    assert _list(world, 3).emails == (in_ops,) and _list(world, 2).emails == (in_sec,)
    assert lists.listings == [datetime.fromisoformat(first.kind_state["lists_since"])]
    assert second.kind_state["lists_cursor"] == sec


def test_a_cycle_ended_on_a_turn_whose_streams_were_cut_lands_on_the_next_that_ends_them(
    world: _World, tracker: FakeTracker, lists: _Lists, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the start a member cycle vouches for is dropped because the turn that
    ended the cycle had its streams cut: a source whose cycle spans turns would then write
    a row only when a cycle's last turn ran its streams to their end."""
    sec, ops = (
        tracker.team(2, "SEC", visibility="private"),
        tracker.team(3, "OPS", visibility="private"),
    )
    tracker.issue(2, sec, updated=11)
    tracker.issue(3, ops, updated=12)
    tracker.member(sec, 1)
    tracker.member(ops, 2)
    world.sources = [_mirrored(_team(sec), _team(ops))]
    _members_spent_after_one_team(tracker, monkeypatch)
    first = _turn(world)
    since = datetime.fromisoformat(first.kind_state["lists_since"])
    cut = [False]
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: cut[0])

    def comments(request: httpx.Request) -> httpx.Response:
        cut[0] = True  # the pass ends before the shared issue stream
        return tracker.default(request)

    tracker.answers["CommentStream"] = comments
    second = _turn(world)  # reads the second team's members: the cycle ends
    assert second.cut and lists.listings == []
    assert second.kind_state["lists_pending"] == since.isoformat()
    cut[0] = False
    del tracker.answers["CommentStream"]
    third = _turn(world)  # reads one team of the next cycle, its streams run to their end
    assert lists.listings == [since] and third.kind_state["lists_pending"] == ""


@pytest.mark.parametrize("owed_at", ["read", "end"])
def test_a_publication_owed_when_the_copies_are_read_or_the_turn_ends_records_no_listing(
    world: _World,
    tracker: FakeTracker,
    lists: _Lists,
    monkeypatch: pytest.MonkeyPatch,
    owed_at: str,
) -> None:
    """Fails when the listing vouches for copies read while a head was not in ClickHouse
    yet, which kept its list, or while one is owed as the turn ends."""
    sec = tracker.team(2, "SEC", visibility="private")
    tracker.issue(2, sec, updated=11)
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(sec))]
    answers = ["owed", ""] if owed_at == "read" else ["", "owed"]
    asked: list[tuple[str, str]] = []

    async def _owed(org: str, namespace: str, suffix: str) -> str:
        asked.append((namespace, suffix))
        return answers[len(asked) - 1]

    monkeypatch.setattr(source_sync_linear_teams.documents, "publications_owed", _owed)
    result = _turn(world)
    assert result.status == "ok" and lists.listings == []
    assert result.note.startswith("publication: a write is not in ClickHouse yet")
    assert asked == [(MIRROR, "#" + _mirrored().source_id)] * 2


def test_a_source_in_the_mirror_reads_the_other_data_sets_through_its_public_teams_alone(
    world: _World, tracker: FakeTracker, lists: _Lists
) -> None:
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.node("projects", 1, updated=10, teams=[eng])
    tracker.node("projects", 2, updated=11, teams=[sec])
    tracker.member(sec, 1)
    world.sources = [_mirrored(_team(eng), _team(sec))]
    _turn(world)
    projects = {u: d for u, d in world.docs.items() if "/project/" in u}
    assert [d["metadata"]["source_container"] for d in projects.values()] == ["projects"]
    (shown,) = projects.values()
    assert access_list.from_json(shown["access_json"]) == access_list.AccessList(anyone=True)


def test_an_attested_source_reads_its_private_teams_for_the_whole_namespace(
    world: _World, tracker: FakeTracker
) -> None:
    eng, sec = tracker.team(1, "ENG"), tracker.team(2, "SEC", visibility="private")
    tracker.issue(1, eng, updated=10)
    tracker.issue(2, sec, updated=11)
    attested = {"at": NOW.isoformat(), "sha256": sha256_text(kind.PRIVATE_TEAMS_ATTESTATION)}
    options = {"private_teams": {"access": "namespace"}, "private_teams_attested": attested}
    world.sources = [
        dataclasses.replace(_teams_source(_team(eng), _team(sec)), kind_options=options)
    ]
    _sync()
    assert set(world.docs) == {_uri(1), _uri(2)}
    teams = _teams(world)
    assert teams[sec]["status"] == kind.TEAM_OK and teams[sec]["private"] == "1"
    assert tracker.ops("TeamMembers") == []


# Where a source in the mirror's turn runs, and when its listing is recorded.


def test_a_tracker_source_in_the_mirror_runs_in_the_mirror_and_another_in_its_namespace() -> None:
    eng = _team(uid(9001))
    assert source_sync._turn_of(_mirrored(eng)) is source_sync_connected.turn
    assert source_sync._turn_of(_teams_source(eng)) is not source_sync_connected.turn


@pytest.mark.parametrize(
    ("item", "full", "recorded"),
    [("team", True, False), ("project", True, True), ("project", False, False)],
)
def test_the_mirror_turn_records_a_full_listing_but_leaves_a_team_source_s_to_its_turn(
    monkeypatch: pytest.MonkeyPatch, item: str, full: bool, recorded: bool
) -> None:
    """Fails when a full listing of a source of teams records the listing: it vouches for
    no list, and its team turn writes the row once its member reads vouch for every one."""
    listings: list[tuple[str, datetime]] = []

    async def _current(src: KnowledgeSource) -> None:
        return None

    async def _mirror(org: str, namespace: str, **kw: Any) -> str:
        return MIRROR

    async def _state(src: KnowledgeSource, mirror: str) -> dict[str, str]:
        return {}

    @contextlib.asynccontextmanager
    async def _costs(*a: Any, **kw: Any) -> AsyncIterator[None]:
        yield

    async def _native(src: KnowledgeSource, state: Any, run: Any) -> source_sync.TurnResult:
        result = source_sync.TurnResult()
        result.full = full
        return result

    async def _owed(org: str, namespace: str, suffix: str) -> str:
        return ""

    async def _record(org: str, namespace: str, source_id: str, name: str, started: Any) -> None:
        listings.append((namespace, started))

    connected = source_sync_connected
    monkeypatch.setattr(connected.sync, "require_current", _current)
    monkeypatch.setattr(source_sync_mirror.mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(connected.sync, "mirror_state", _state)
    monkeypatch.setattr(source_sync_mirror.private_sync, "mirror_costs", _costs)
    monkeypatch.setattr(connected.source_sync_linear, "turn", _native)
    monkeypatch.setattr(connected.documents, "publications_owed", _owed)
    monkeypatch.setattr(connected.mirror_store, "record_listing", _record)
    now = time.monotonic()
    run = source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=10)
    before = datetime.now(UTC)
    asyncio.run(connected.turn(_mirrored({"type": item, "id": uid(9001)}), {}, run))
    assert [ns for ns, _ in listings] == ([MIRROR] if recorded else [])
    assert all(started >= before for _, started in listings)  # the turn's start


# --- a fresh read of a copy the turn wrote -----------------------------------------------


@pytest.fixture
def fresh_asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """A fresh read of the world's copies under no exclusion rule, its leg's audit row
    dropped: each sync request it makes, by source name."""
    asked: list[str] = []

    async def _no_rules(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def _emit(*args: Any, **kwargs: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def _lease(org: str, namespace: str, **kwargs: Any) -> AsyncIterator[None]:
        yield

    async def _request_sync(src: KnowledgeSource, *, delivered: bool = True) -> None:
        asked.append(src.name)

    monkeypatch.setattr(rules_store, "read_active", _no_rules)
    monkeypatch.setattr(broker, "_emit", _emit)
    monkeypatch.setattr(source_ops, "sources_lease", _lease)
    monkeypatch.setattr(source_push, "request_sync", _request_sync)
    fresh._SYNC_ASKED.clear()
    yield asked
    fresh._SYNC_ASKED.clear()


def _read_fresh(world: _World, uri: str) -> Fresh | FreshUnavailable:
    """The copy at `uri` the world holds, read again as `knowledge.get` with `fresh` reads
    it."""
    item = fresh.item_of(ORG, NS, {"source_uri": uri, **world.docs[uri]})
    assert item is not None

    async def _read() -> Fresh | FreshUnavailable:
        got = await fresh.verify(item, reach(), deadline=time.monotonic() + 5)
        assert await background.drain_task_sets(timeout_s=5)
        return got

    return asyncio.run(_read())


def test_a_fresh_read_of_a_copy_a_first_turn_wrote_reads_it_unchanged(
    world: _World, tracker: FakeTracker, fresh_asked: list[str]
) -> None:
    """A team's first turn stamps the copy with the issue's own change, though a comment
    changed later, and records that comment's time: a fresh read finds the copy
    unchanged and asks nothing; a comment posted after the copy reads changed."""
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    metadata = world.docs[_uri(1)]["metadata"]
    assert (metadata["source_revision"], metadata["source_commented_at"]) == (at(10), at(11))
    got = _read_fresh(world, _uri(1))
    assert isinstance(got, Fresh)
    assert (got.state, got.changed, got.revision) == ("present", False, at(10))
    assert fresh_asked == []
    tracker.comment(1, 2, updated=20)
    got = _read_fresh(world, _uri(1))
    assert isinstance(got, Fresh)
    assert (got.state, got.changed, got.revision) == ("present", True, at(20))
    assert fresh_asked == [world.sources[0].name]


def test_a_fresh_read_of_a_copy_without_its_comment_time_compares_the_issue_alone(
    world: _World, tracker: FakeTracker, fresh_asked: list[str]
) -> None:
    """A copy written before the turn recorded its newest comment, or by a build that does
    not record it: a comment reads nothing, and the issue's own change reads changed."""
    eng = tracker.team(1, "ENG")
    tracker.issue(1, eng, updated=10)
    tracker.comment(1, 1, updated=11)
    world.sources = [_teams_source(_team(eng))]
    _sync()
    del world.docs[_uri(1)]["metadata"]["source_commented_at"]
    tracker.comment(1, 2, updated=20)
    got = _read_fresh(world, _uri(1))
    assert isinstance(got, Fresh) and (got.changed, got.revision) == (False, at(10))
    assert fresh_asked == []
    tracker.issues[uid(1)]["updatedAt"] = at(30)
    got = _read_fresh(world, _uri(1))
    assert isinstance(got, Fresh) and (got.changed, got.revision) == (True, at(30))


@pytest.mark.parametrize(
    ("item", "visibility", "reached"),
    [
        # Moved to a project of a team the source does not read.
        ({"type": "team", "include": ["documents"]}, "public", False),
        # A workspace reads every public team's projects.
        ({"type": "workspace", "include": ["documents"]}, "public", True),
        # A private team the source withholds reaches nothing, on a workspace too.
        ({"type": "workspace", "include": ["documents"]}, "private", False),
    ],
)
def test_a_fresh_read_of_a_document_the_turn_wrote_reads_its_project_as_the_turn_does(
    world: _World,
    tracker: FakeTracker,
    fresh_asked: list[str],
    item: dict[str, Any],
    visibility: str,
    reached: bool,
) -> None:
    """A project document a team or workspace source wrote reads present, unchanged, in one
    request while a team the source reads documents through reaches its project. Once its
    project is reached only by another team, it reads `moved` where the turn's full listing
    no longer reaches it and retires its copy, and present where the turn keeps it."""
    eng = tracker.team(1, "ENG")
    link = "https://tracker.example.com/acme/document/plan-1c2d"
    project = {"id": uid(8100), "name": "Planner"}
    doc = tracker.node(
        "documents", 1, updated=10, url=link, project=project, teams=[eng], trashed=False
    )
    world.sources = [_teams_source({**item, "id": eng} if item["type"] == "team" else item)]
    _sync()
    assert link in world.docs
    tracker.requests.clear()
    got = _read_fresh(world, link)
    assert isinstance(got, Fresh)
    assert (got.state, got.changed, got.revision, got.permalink) == ("present", False, at(10), link)
    assert [r["op"] for r in tracker.requests] == ["DocumentReach"]
    assert fresh_asked == []
    other = tracker.team(2, "OPS", visibility=visibility)
    tracker.sets["documents"][doc]["teams"] = [other]
    got = _read_fresh(world, link)
    assert isinstance(got, Fresh)
    assert (got.state, got.changed) == (("present", False) if reached else ("moved", True))
    assert fresh_asked == ([] if reached else [world.sources[0].name])
    _full(world)
    _sync()
    assert (link in world.docs) is reached


def test_a_fresh_read_of_an_archived_document_reads_it_as_the_turn_keeps_it(
    world: _World, tracker: FakeTracker, fresh_asked: list[str]
) -> None:
    """The turn keeps an archived project document's copy, marked archived: a fresh read
    finds it present, archived and unchanged, and asks nothing."""
    eng = tracker.team(1, "ENG")
    link = "https://tracker.example.com/acme/document/plan-1c2d"
    project = {"id": uid(8100), "name": "Planner"}
    tracker.node(
        "documents",
        1,
        updated=10,
        url=link,
        project=project,
        teams=[eng],
        trashed=False,
        archivedAt=at(9),
    )
    world.sources = [_teams_source(_team(eng, include=["documents"]))]
    _sync()
    assert world.docs[link]["metadata"]["source_status"] == "archived"
    got = _read_fresh(world, link)
    assert isinstance(got, Fresh)
    assert (got.state, got.status, got.changed) == ("present", "archived", False)
    assert fresh_asked == []

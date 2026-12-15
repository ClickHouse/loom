"""The sync turn of a `slack` source past its channel check: threads and channel-days
written with turn maps and permalinks, leg 1 and the walk, the two answers a deletion
needs, moved messages, the purge queues, stopped channels, the reply rounds and the
errors that end one channel's legs, over a fake Slack (`tests.unit.slack_fake`) and
recording fakes of the document store."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from server.knowledge.app import document_state, source_sync, source_sync_slack
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import DiscussionItem, TurnMap
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, held_set_of
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.document_purge import PurgeResult
from tests.unit.slack_fake import TEAM, TOKEN
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    T0,
    _added,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world

ANA, BEN = "U0000ANA1", "U0000BEN1"
DAY = T0.replace(hour=12)  # 13 Dec 2026, after the channel's read_from
METADATA_KEYS = {
    "source_item_type",
    "source_team_id",
    "source_channel_id",
    "source_channel_name",
    "source_first_message_at",
    "source_message_count",
    "source_last_message_ts",
    "source_reply_count",
    "source_listing_sha256",
    "read_at",
    "text_sha256",
}


class _Docs:
    """The documents the turn writes, removes, retires and purges, read back as
    `store.every_copy` reads them."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, str]] = {}
        self.heads: dict[str, document_state.HeadFacts] = {}
        self.maps: dict[tuple[str, int], TurnMap] = {}
        self.items: list[tuple[dict[str, Any], DiscussionItem, dict[str, Any]]] = []
        self.removals: list[tuple[str, list[str]]] = []
        self.retired: list[str] = []
        self.purges: list[dict[str, Any]] = []
        self.held: HeldSet | Exception = held_set_of([])

    async def every_copy(self, org: str, namespace: str, tag: str) -> list[dict[str, str]]:
        return [dict(r) for r in self.rows.values()]

    async def write_item(
        self, src: KnowledgeSource, f: Any, item: DiscussionItem, **kw: Any
    ) -> bool:
        uri, md = item.meta.address, dict(item.metadata)
        self.items.append((dict(f), item, kw))
        head = self.heads.get(uri)
        revision = (head.revision if head else 0) + 1
        doc_id = head.doc_id if head and not head.deleted else f"doc-{len(self.items)}"
        self.heads[uri] = document_state.HeadFacts(0, False, None, "-", doc_id, revision, {}, ())
        self.maps[(uri, revision)] = item.turn_map
        self.rows[uri] = {
            "source_uri": uri,
            "file_id": str(f["id"]),
            "source_revision": str(f["modifiedTime"]),
            "read_at": md["read_at"],
            "text_sha256": md["text_sha256"],
            "message_count": str(md["source_message_count"]),
            "reply_count": str(md["source_reply_count"]),
            "last_message_ts": md["source_last_message_ts"],
            "first_message_at": md["source_first_message_at"],
            "listing_sha256": md["source_listing_sha256"],
            "searchable": "1",
        }
        return True

    def _gone(self, uri: str) -> None:
        self.rows.pop(uri, None)
        if (head := self.heads.get(uri)) is not None:
            self.heads[uri] = head._replace(deleted=True)

    async def head_facts(self, org: str, ns: str, keys: Any) -> dict[str, Any]:
        return {k: self.heads[k] for k in keys if k in self.heads}

    async def turn_maps(self, org: str, ns: str, pairs: Any) -> dict[tuple[str, int], TurnMap]:
        return {p: self.maps[p] for p in pairs if p in self.maps}

    async def privacy_remove(self, org: str, ns: str, uris: Any, **kw: Any) -> RemoveResult:
        held = kw["held"]
        self.removals.append((kw["cause"], list(uris)))
        out = RemoveResult()
        for uri in uris:
            if held.covers(kw["source"].name, uri):
                out.deferred.append(uri)
            else:
                self._gone(uri)
                out.removed.append(uri)
        return out

    async def retire(self, src: KnowledgeSource, uri: str) -> bool:
        self.retired.append(uri)
        self._gone(uri)
        return True

    async def purge(self, org: str, ns: str, uris: Any, **kw: Any) -> PurgeResult:
        self.purges.append({"uris": list(uris), **kw})
        return PurgeResult(done=list(uris), left=[], statements=1)

    async def held_set(self, org: str, ns: str) -> HeldSet:
        if isinstance(self.held, Exception):
            raise self.held
        return self.held

    async def no_deferred(self, org: str, ns: str, *, source_name: str) -> set[str]:
        return set()

    def written(self) -> list[str]:
        return [item.meta.address for _, item, _ in self.items]


@pytest.fixture
def docs(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Docs:
    d = _Docs()
    world.store.every_copy = d.every_copy  # type: ignore[attr-defined]
    world.slack.users[ANA] = {"id": ANA, "real_name": "Ana Lima", "profile": {"email": "a@x.io"}}
    world.slack.users[BEN] = {"id": BEN, "real_name": "Ben Ode", "profile": {}}
    m = source_sync_slack
    monkeypatch.setattr(m.discussion_writes, "write_item", d.write_item)
    monkeypatch.setattr(m.document_state, "head_facts", d.head_facts)
    monkeypatch.setattr(m.discussion_turns, "turn_maps", d.turn_maps)
    monkeypatch.setattr(m.document_removals, "privacy_remove", d.privacy_remove)
    monkeypatch.setattr(m.document_removals, "deferred_uris", d.no_deferred)
    monkeypatch.setattr(m.document_purge, "purge_documents", d.purge)
    monkeypatch.setattr(m.legal_holds, "held_set", d.held_set)
    monkeypatch.setattr(source_sync, "retire", d.retire)

    async def _current(src: KnowledgeSource) -> KnowledgeSource:
        return src

    async def _free(src: KnowledgeSource, uri: str) -> bool:
        return True

    monkeypatch.setattr(source_sync, "require_current", _current)
    monkeypatch.setattr(source_sync, "_may_write", _free)
    monkeypatch.setattr(m, "_CACHE", type(m._CACHE)())
    return d


def _ts(at: datetime) -> str:
    return slack_domain.ts_of(at)


def _msg(at: datetime, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": _ts(at), "user": user, "text": text, **kw}


def _thread(world: _World, cid: str, at: datetime, replies: list[datetime]) -> str:
    """A thread started at `at` with a reply at each of `replies`; its ts."""
    ts = _ts(at)
    latest = _ts(replies[-1]) if replies else ts
    parent = _msg(at, "the plan", thread_ts=ts, reply_count=len(replies), latest_reply=latest)
    world.slack.messages.setdefault(cid, []).append(parent)
    world.slack.threads[(cid, ts)] = [parent] + [
        _msg(r, f"reply {i}", BEN, thread_ts=ts) for i, r in enumerate(replies)
    ]
    return ts


def _drop_reply(world: _World, cid: str, ts: str, index: int) -> None:
    thread = world.slack.threads[(cid, ts)]
    del thread[index + 1]
    parent = thread[0]
    parent["reply_count"] = len(thread) - 1
    parent["latest_reply"] = thread[-1]["ts"]


def _thread_uri(cid: str, ts: str) -> str:
    return slack_domain.thread_address(TEAM, cid, ts)


def _day_uri(cid: str, at: datetime) -> str:
    return slack_domain.day_address(TEAM, cid, at.date())


def _requests_of(world: _World, method: str) -> list[httpx.Request]:
    return [r for r in world.slack.requests if r.url.path.endswith(method)]


# ---- what is written --------------------------------------------------------------------


def test_a_thread_and_a_channel_day_are_written_with_turn_maps_and_permalinks(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5), DAY + timedelta(days=1)])
    world.slack.messages[DESIGN] += [
        _msg(DAY + timedelta(hours=1), "standup at ten"),
        _msg(DAY + timedelta(hours=2), "see <@U0000BEN1>", BEN),
    ]
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok"
    # AC-S1: no request names a channel the source does not hold.
    named = {r.url.params.get("channel") for r in world.slack.requests} - {None}
    assert named == {DESIGN} and not {LEADERSHIP, RANDOM} & named
    assert docs.written() == [_thread_uri(DESIGN, ts), _day_uri(DESIGN, DAY)]
    (f, thread, kw), (g, day, day_kw) = docs.items
    assert f["name"] == thread.title == "#design · thread started 12:00 UTC · 13 Dec 2026"
    assert f["webViewLink"] == slack_domain.permalink("https://acme.slack.com/", DESIGN, ts)
    assert f["modifiedTime"] == source_sync.stamp_of(DAY + timedelta(days=1))
    assert thread.meta.item_time == DAY + timedelta(days=1)
    assert set(thread.metadata) == METADATA_KEYS | {"source_thread_ts"}
    assert kw == {"ingested_format": "slack", "description": "Slack thread in #design"}
    assert thread.metadata["source_reply_count"] == 2
    assert [t.turn_id for t in thread.turn_map.turns] == [1, 2, 3]
    assert "the plan" not in json.dumps(dict(thread.metadata))
    assert g["name"] == "#design · messages of 13 Dec 2026"
    assert day.text.startswith("# 13 Dec 2026 UTC") and "@Ben Ode" in day.text
    assert set(day.metadata) == METADATA_KEYS | {"source_day"}
    assert day_kw["description"] == "Slack messages in #design"
    assert day.meta.item_rules_only


def test_the_first_reading_starts_at_the_read_floor(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    floor = slack_domain.read_floor(T0.isoformat(), 30)
    assert floor is not None
    before = _thread(world, DESIGN, floor - timedelta(seconds=1), [floor])
    after = _thread(world, DESIGN, floor + timedelta(seconds=1), [floor + timedelta(minutes=1)])
    _turn(world, src, monkeypatch)
    oldest = {r.url.params["oldest"] for r in _requests_of(world, "conversations.history")}
    assert _ts(floor) in oldest
    assert _thread_uri(DESIGN, after) in docs.written()
    assert _thread_uri(DESIGN, before) not in docs.written()


def test_an_unchanged_listing_writes_nothing_and_reads_no_replies_or_names(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=1), "hello"))
    _turn(world, src, monkeypatch)
    written = len(docs.items)
    world.advance(900)
    quiet = _turn(world, src, monkeypatch)
    assert quiet.status == "ok" and len(docs.items) == written
    assert "users.info" not in world.slack.methods()
    # The one replies read is the reply round's, never the listing's.
    assert world.slack.methods() == [
        "auth.test",
        "users.conversations",
        "conversations.history",
        "conversations.replies",
    ]


def test_a_thread_that_only_grew_waits_an_hour_in_leg_1(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    start = world.now[0] - timedelta(hours=1)
    ts = _thread(world, DESIGN, start, [start + timedelta(minutes=1)])
    _turn(world, src, monkeypatch)
    world.advance(900)
    reply = _msg(world.now[0], "one more", BEN, thread_ts=ts)
    world.slack.threads[(DESIGN, ts)].append(reply)
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(reply_count=2, latest_reply=reply["ts"])
    held = _turn(world, src, monkeypatch)
    assert held.skipped == 1 and not _requests_of(world, "conversations.replies")
    world.advance(3600)
    _turn(world, src, monkeypatch)
    assert docs.items[-1][1].metadata["source_reply_count"] == 2


# ---- deletions --------------------------------------------------------------------------


def test_a_thread_gone_from_slack_is_removed_on_two_answers(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    kept = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    gone = _thread(world, DESIGN, DAY + timedelta(hours=1), [DAY + timedelta(hours=2)])
    _turn(world, src, monkeypatch)
    # Both parents leave the listing; Slack still answers for one of the threads.
    world.slack.messages[DESIGN] = []
    del world.slack.threads[(DESIGN, gone)]
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_thread_uri(DESIGN, gone)])]
    assert result.removed == 1 and _thread_uri(DESIGN, kept) in docs.rows
    asked = [r.url.params for r in _requests_of(world, "conversations.replies")]
    assert sorted(p["ts"] for p in asked if p["limit"] == "1") == sorted([kept, gone])


def test_a_deleted_reply_rewrites_the_thread_and_purges_its_older_versions_an_hour_later(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5), DAY + timedelta(minutes=9)])
    _turn(world, src, monkeypatch)
    _drop_reply(world, DESIGN, ts, 0)
    world.advance(900)
    turn_at = world.now[0]
    _turn(world, src, monkeypatch)
    uri = _thread_uri(DESIGN, ts)
    queued = json.loads(world.store.states["eng-slack"]["detail"])["slack_purge_below"]
    assert queued == {uri: [2, turn_at.replace(microsecond=0).isoformat()]}
    assert docs.purges == []  # younger than an hour
    world.advance(3601)
    _turn(world, src, monkeypatch)
    assert docs.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "window"}]
    detail = json.loads(world.store.states["eng-slack"]["detail"])
    assert detail["slack_purge_below"] == {}


def test_a_day_whose_only_message_moved_into_a_thread_is_retired_and_purged_whole(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    first = _msg(DAY, "lunch?")
    world.slack.messages[DESIGN] = [first]
    _turn(world, src, monkeypatch)
    day = _day_uri(DESIGN, DAY)
    assert docs.written() == [day]
    doc_id = docs.heads[day].doc_id
    # A reply makes the message a thread parent.
    first.update(thread_ts=first["ts"], reply_count=1, latest_reply=_ts(DAY + timedelta(hours=1)))
    world.slack.threads[(DESIGN, first["ts"])] = [
        first,
        _msg(DAY + timedelta(hours=1), "yes", BEN, thread_ts=first["ts"]),
    ]
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert _thread_uri(DESIGN, first["ts"]) in docs.written()
    assert docs.retired == [day] and docs.removals == [] and result.removed == 1
    whole = json.loads(world.store.states["eng-slack"]["detail"])["slack_purge_whole"]
    assert list(whole) == [day] and whole[day][0] == doc_id
    world.advance(3601)
    _turn(world, src, monkeypatch)
    (purge,) = docs.purges
    assert purge["uris"] == [day] and purge["removed_doc_ids"] == {day: {doc_id}}
    assert purge["vectors"] == "window" and "below_revision" not in purge
    assert purge["removed_at"][day].tzinfo is None


def test_a_day_that_lost_a_message_with_no_thread_in_its_span_is_removed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(DAY, "temporary")]
    _turn(world, src, monkeypatch)
    world.slack.messages[DESIGN] = []
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_day_uri(DESIGN, DAY)])]
    reread = [
        r for r in _requests_of(world, "conversations.history") if "inclusive" in r.url.params
    ]
    assert reread and reread[0].url.params["oldest"] == _ts(slack_domain.day_start(DAY.date()))


# ---- stopped channels and holds ---------------------------------------------------------


def test_a_private_channel_s_documents_are_removed_then_its_removal_settles(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.channel(DESIGN, "design", private=True)
    world.advance(900)
    second = _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", [_thread_uri(DESIGN, ts)])]
    entry = second.kind_state["slack_channels"][DESIGN]
    assert (entry["status"], entry["removal"]) == ("channel_private", "")
    world.advance(900)
    third = _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1
    assert third.kind_state["slack_channels"][DESIGN]["removal"] == "done"
    assert "conversations.history" not in world.slack.methods()


def test_unreadable_holds_remove_nothing_while_the_turn_still_writes(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    gone = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.messages[DESIGN] = [_msg(DAY + timedelta(hours=3), "new")]
    del world.slack.threads[(DESIGN, gone)]
    docs.held = HoldsUnreadable("holds unread")
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and docs.removals == [] and docs.retired == []
    assert docs.written()[-1] == _day_uri(DESIGN, DAY)
    docs.held = held_set_of([])
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_thread_uri(DESIGN, gone)])]


def test_a_channel_dropped_from_the_source_has_its_documents_retired(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    other = {"type": "channel", "id": LEADERSHIP, "read_from": T0.isoformat()}
    moved = dataclasses.replace(src, items=[other])
    world.advance(900)
    _turn(world, moved, monkeypatch)
    assert docs.retired == [_thread_uri(DESIGN, ts)]


# ---- errors -----------------------------------------------------------------------------


def test_one_channel_s_failure_ends_only_its_legs(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    links = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP)]
    src = _added(world, links=links)
    world.slack.messages[LEADERSHIP] = [_msg(DAY, "budget")]
    world.slack.queue("conversations.history", httpx.Response(503))
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed" and "http_503" in result.error
    assert docs.written() == [_day_uri(LEADERSHIP, DAY)]
    design = [r for r in _requests_of(world, "conversations.history")]
    assert sum(r.url.params["channel"] == DESIGN for r in design) == 1  # not walked
    entries = result.kind_state["slack_channels"]
    assert entries[LEADERSHIP]["walked_at"] and not entries[DESIGN]["walked_at"]


def test_an_unexpected_error_keeps_the_turn_s_state(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)

    async def _boom(t: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(source_sync_slack, "_recheck", _boom)
    result = _turn(world, src, monkeypatch)
    assert (result.status, result.error) == ("failed", "RuntimeError")
    assert result.kind_state["slack_channels"][DESIGN]["since"]
    assert "slack_channel_cursor" in result.kind_state

    async def _gone(t: Any) -> None:
        raise source_sync.SourceGone("removed")

    monkeypatch.setattr(source_sync_slack, "_recheck", _gone)
    with pytest.raises(source_sync.SourceGone):
        _turn(world, src, monkeypatch)


def test_a_rate_limit_in_a_listing_ends_the_turn_and_records_when_to_ask_again(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.queue("conversations.history", httpx.Response(429, headers={"Retry-After": "60"}))
    result = _turn(world, src, monkeypatch)
    assert result.status == "rate_limited"
    assert result.kind_state["next_due_at"] == (world.now[0] + timedelta(seconds=60)).isoformat()


def test_a_thread_past_the_message_bound_is_given_up(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    replies = [DAY + timedelta(seconds=i + 1) for i in range(source_sync_slack.MAX_ITEM_MESSAGES)]
    ts = _thread(world, DESIGN, DAY, replies)
    result = _turn(world, src, monkeypatch)
    assert result.reasons == {"too_large": 1}
    assert result.waits[f"{DESIGN}/{ts}"][2] == "too_large"
    assert docs.items == []


# ---- the reply rounds -------------------------------------------------------------------


def test_the_reply_round_rereads_an_older_thread_and_rewrites_an_edited_reply(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    old = world.now[0] - timedelta(days=10)
    ts = _thread(world, DESIGN, old, [old + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, ts)]
    world.slack.threads[(DESIGN, ts)][1]["text"] = "reply edited"
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")] == [ts]
    assert "reply edited" in docs.items[-1][1].text
    assert result.kind_state["slack_old_reply_edits_reflected_at"]
    assert result.kind_state["slack_reply_edits_reflected_at"]  # an empty round is served


def test_the_quota_spreads_a_round_over_its_target_at_the_measured_spacing() -> None:
    def turn_with(gap: float, started: str = "") -> Any:
        rounds = {k: source_sync_slack._round_state({"started": started}) for k in ("r",)}
        return dataclasses.make_dataclass("T", ["rounds", "now", "gap_s"])(rounds, T0, gap)

    recent = [{"source_uri": f"slack://T/C/{i:05d}"} for i in range(4000)]
    older = [{"source_uri": f"slack://T/C/{i:05d}"} for i in range(6720)]
    t = turn_with(900.0)
    assert source_sync_slack._quota(t, "r", recent, target_s=20 * 3600) == 50
    assert source_sync_slack._quota(t, "r", older, target_s=7 * 86400, least=5) == 10
    late = turn_with(1200.0, (T0 - timedelta(hours=10)).isoformat())
    assert source_sync_slack._quota(late, "r", recent[:2000], target_s=20 * 3600) == 67


def test_the_served_reply_time_is_the_mark_at_or_before_the_cursor() -> None:
    marks: list[list[str]] = []
    for i in range(30):
        source_sync_slack._mark(marks, f"u{i:02d}", f"t{i:02d}")
    assert len(marks) <= source_sync_slack.RECHECK_MARKS
    source_sync_slack._mark(marks, "u99", marks[-1][1])
    assert marks[-1][0] == "u99"
    r = {"prev_started": "t00", "prev_marks": [["b", "t01"], ["d", "t02"]], "after": "c"}
    assert source_sync_slack._checked_at(r) == "t01"
    assert source_sync_slack._checked_at({**r, "after": ""}) == "t00"
    assert source_sync_slack._checked_at({**r, "prev_started": ""}) == ""


def test_a_walk_s_start_retries_its_channel_s_given_up_items_once() -> None:
    result = source_sync.TurnResult()
    spent = source_sync._WAIT_PASSES
    result.waits = {
        f"{DESIGN}/1.000001": ["r", spent, "http_503"],
        f"{DESIGN}/2.000002": ["r", spent, "too_large"],
        f"{LEADERSHIP}/3.000003": ["r", spent, "http_503"],
    }
    t = dataclasses.make_dataclass("T", ["entries", "now", "result"])(
        {DESIGN: slack_domain.channel_entry()}, T0, result
    )
    source_sync_slack._begin_walk(t, DESIGN)
    assert result.waits[f"{DESIGN}/1.000001"][1] == spent - 1
    assert result.waits[f"{DESIGN}/2.000002"][1] == spent
    assert result.waits[f"{LEADERSHIP}/3.000003"][1] == spent


# ---- names and lanes --------------------------------------------------------------------


def test_names_are_read_once_and_an_email_only_with_its_scope(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(DAY, "hi")]
    _turn(world, src, monkeypatch)
    ((_, day, _),) = docs.items
    assert [(p.name, p.email) for p in day.turn_map.participants] == [("Ana Lima", "a@x.io")]
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=1), "again"))
    world.advance(4000)
    _turn(world, src, monkeypatch)
    assert not _requests_of(world, "users.info")  # cached
    world.slack.scopes = "channels:history,channels:read,users:read"
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=2), "third"))
    world.advance(4000)
    _turn(world, src, monkeypatch)
    assert len(_requests_of(world, "users.info")) == 1  # the key without the email
    assert [p.email for p in docs.items[-1][1].turn_map.participants] == [""]


def test_sources_of_one_token_share_a_lane(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _added(world)
    other = dataclasses.replace(src, name="other-slack")
    monkeypatch.setattr(source_sync_slack.source_ops, "credential_of", lambda s, **kw: TOKEN)
    assert source_sync_slack.lane_of(src) == source_sync_slack.lane_of(other)
    monkeypatch.setattr(source_sync_slack.source_ops, "credential_of", lambda s, **kw: "")
    assert source_sync_slack.lane_of(src).startswith("src:")


def test_a_turn_with_its_share_spent_lists_nothing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    monkeypatch.setattr(source_sync_slack, "SLACK_TURN_SHARE", 0.0)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and "conversations.history" not in world.slack.methods()
    assert asyncio.iscoroutinefunction(source_sync_slack.turn)


def test_the_follow_gauge_reads_the_oldest_time_of_each_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC

    from server.observability import otel_probes

    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    rows = [
        ("2026-12-14T12:00:00+00:00", "2026-12-15T11:00:00+00:00"),
        ("2026-12-13T12:00:00+00:00", ""),  # a recent round that never finished
        ("", "not a time"),
        ("2026-12-15T00:00:00", "2026-12-15T10:00:00+00:00"),  # a naive time is skipped
    ]
    assert otel_probes._slack_follow_series(rows, now) == [
        (172800.0, {"check": "walk"}),
        (7200.0, {"check": "recent_replies"}),
    ]
    assert otel_probes._slack_follow_series([("", "")], now) == []

    class _Client:
        sql = ""

        def query(self, sql: str) -> Any:
            _Client.sql = sql
            return type("R", (), {"result_rows": rows[:1]})()

    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    assert otel_probes._probe_slack_follow(_Client(), now) == [
        (86400.0, {"check": "walk"}),
        (3600.0, {"check": "recent_replies"}),
    ]
    assert "source_kind = 'slack'" in _Client.sql and "active" in _Client.sql
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", False)
    _Client.sql = ""
    assert otel_probes._probe_slack_follow(_Client(), now) == []
    assert _Client.sql == ""

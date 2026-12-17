"""A `slack` source's turn under the sync gate: retention bounds the walk and keeps out a
thread past it, a thread removed for retention comes back with a new reply, the opt-out
reaction removes a thread or leaves a message out of its day, and exclusion rules judge a
thread on its listing and a channel-day per message, over the fakes of
`test_knowledge_source_sync_slack`."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from server.knowledge.app import source_sync_slack
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.source_rules import Rule, RuleSet, parse_rule
from tests.unit.slack_fake import SCOPES
from tests.unit.test_knowledge_source_slack import DESIGN, _added, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import (
    ANA,
    BEN,
    _day_uri,
    _Docs,
    _msg,
    _requests_of,
    _thread,
    _thread_uri,
    _ts,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs

REACTION = "no_entry_sign"
CAROL = "U0000CAR1"


def _rule(world: _World, rule_id: str, kind: str, value: dict[str, str], *, age_s: float) -> Rule:
    """An active rule of the source, saved `age_s` seconds before the turn's now."""
    rule_kind, v, keys = parse_rule("slack", kind, value, "")
    rule = Rule(rule_id, rule_kind, v, keys, "", "", world.now[0] - timedelta(seconds=age_s))
    rules = world.rules.rules if world.rules is not None else ()
    world.rules = RuleSet((*rules, rule), kind="slack")
    return rule


def _reacted(message: dict[str, Any], name: str = REACTION) -> dict[str, Any]:
    message["reactions"] = [{"name": name, "users": [BEN], "count": 1}]
    return message


def _with_reactions(world: _World) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"


def _replies_read(world: _World) -> list[str]:
    return [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")]


# ---- retention ---------------------------------------------------------------------------


def test_retention_keeps_out_a_thread_past_it_and_lists_no_day_before_the_cut_off(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose last message is past retention is fetched or written,
    when one with a reply inside it is not, or when the walk lists below the cut-off's
    UTC day."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    cutoff = world.now[0] - timedelta(days=30)
    day = slack_domain.day_start(cutoff.date())
    past = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    alive = _thread(world, DESIGN, day + timedelta(hours=3), [world.now[0] - timedelta(days=2)])
    older = _thread(world, DESIGN, day - timedelta(days=3), [world.now[0] - timedelta(days=1)])
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, alive)]
    assert past not in _replies_read(world) and older not in _replies_read(world)
    gate = world.gates[-1]
    assert list(gate.kept_now["retention"]) == [f"{DESIGN}/{past}"]
    oldest = {r.url.params["oldest"] for r in _requests_of(world, "conversations.history")}
    assert min(oldest, key=slack_domain.ts_key) == _ts(day)


def test_with_retention_a_stored_thread_started_before_the_cut_off_is_read_alone(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk lists the days of a stored thread started before the cut-off
    instead of reading its parent alone, or misses a reply, a deletion or the reaction."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(days=100)
    grown = _thread(world, DESIGN, start, [start + timedelta(hours=1), world.now[0]])
    gone = _thread(world, DESIGN, start + timedelta(hours=2), [start + timedelta(hours=3)])
    opted = _thread(world, DESIGN, start + timedelta(hours=4), [world.now[0]])
    _reacted(world.slack.threads[(DESIGN, opted)][0])
    for ts in (grown, gone, opted):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
    world.slack.messages[DESIGN] = [m for m in world.slack.messages[DESIGN] if m["ts"] != gone]
    del world.slack.threads[(DESIGN, gone)]
    _turn(world, src, monkeypatch)
    alone = [
        r.url.params["oldest"]
        for r in _requests_of(world, "conversations.history")
        if r.url.params.get("limit") == "1"
    ]
    assert sorted(alone) == sorted([grown, gone, opted])
    assert _thread_uri(DESIGN, grown) in docs.written()
    assert sorted(docs.removals) == [
        ("optout", [_thread_uri(DESIGN, opted)]),
        ("store_deleted", [_thread_uri(DESIGN, gone)]),
    ]


def _removed_days(
    monkeypatch: pytest.MonkeyPatch, days: list[tuple[str, date]]
) -> list[tuple[str, date]]:
    """`retention_removed_days` answering `days` after the cursor; each call's cursor."""
    asked: list[tuple[str, date]] = []

    async def removed(
        org: str, ns: str, name: str, *, after: tuple[str, date]
    ) -> list[tuple[str, date]]:
        asked.append(after)
        return [d for d in days if d > after]

    monkeypatch.setattr(source_sync_slack.slack_removals, "retention_removed_days", removed)
    return asked


def test_a_thread_removed_for_retention_comes_back_with_a_new_reply(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day Loom removed for retention is not read again, when a parent there
    whose new reply is inside retention is not written as a new item, or when one without
    a new reply costs a replies read."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=40)
    back = _thread(world, DESIGN, start, [start + timedelta(hours=1), world.now[0]])
    still = _thread(world, DESIGN, start + timedelta(hours=2), [start + timedelta(hours=3)])
    asked = _removed_days(monkeypatch, [(DESIGN, start.date())])
    result = _turn(world, src, monkeypatch)
    assert asked == [("", date(1970, 1, 1))]
    assert _thread_uri(DESIGN, back) in docs.written()
    (item,) = [i for _, i, _ in docs.items if i.meta.address == _thread_uri(DESIGN, back)]
    assert item.meta.item_time == world.now[0]  # the new reply's time
    assert still not in _replies_read(world)
    rounds = result.kind_state[source_sync_slack.RETURNS]
    assert (rounds["after"], rounds["started"]) == ("", "")
    assert rounds["prev_started"]
    # A round that read all its days waits a week before the next statement.
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(asked) == 1


def test_the_retention_returns_cursor_carries_to_the_next_turn(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    first = (world.now[0] - timedelta(days=60)).date()
    days = [(DESIGN, first + timedelta(days=i)) for i in range(8)]
    asked = _removed_days(monkeypatch, days)
    result = _turn(world, src, monkeypatch)
    rounds = result.kind_state[source_sync_slack.RETURNS]
    read = [d for d in days if f"{d[0]}/{d[1].isoformat()}" <= rounds["after"]]
    assert 1 <= len(read) < len(days) and rounds["started"]
    assert source_sync_slack.RETURNS not in source_sync_slack.CHECKED_KEY
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert asked[-1] == read[-1]


def test_no_retention_reads_no_removal_record(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    asked = _removed_days(monkeypatch, [(DESIGN, date(2026, 10, 1))])
    _turn(world, src, monkeypatch)
    assert asked == []


# ---- the opt-out reaction ----------------------------------------------------------------


def test_a_thread_with_the_reaction_is_never_read_and_its_copy_is_removed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose first message carries the reaction is fetched, named or
    written, or when its stored copy stays (or is removed twice under a hold)."""
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    day = world.now[0] - timedelta(hours=3)
    new = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    stored = _thread(world, DESIGN, day + timedelta(minutes=10), [day + timedelta(minutes=20)])
    held = _thread(world, DESIGN, day + timedelta(minutes=30), [day + timedelta(minutes=40)])
    for ts in (new, stored, held):
        _reacted(world.slack.threads[(DESIGN, ts)][0])
    for ts in (stored, held):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
    world.held = HeldSet({}, {_thread_uri(DESIGN, held): (1,)})
    result = _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []
    assert "users.info" not in world.slack.methods()
    ((cause, uris),) = docs.removals  # newest first, as the listing reads them
    assert (cause, sorted(uris)) == ("optout", [_thread_uri(DESIGN, t) for t in (stored, held)])
    assert result.skipped >= 3
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1  # the deferred one is not handed on again


def test_a_lost_reactions_scope_fails_the_turn_before_any_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    result = _turn(world, src, monkeypatch)
    assert (result.status, result.error) == ("credential_invalid", source_sync_slack.REACTIONS_LOST)
    assert world.slack.methods() == ["auth.test"]


def test_an_unthreaded_message_with_the_reaction_leaves_its_day(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "lunch?"),
        _reacted(_msg(day + timedelta(minutes=1), "keep me out", BEN)),
    ]
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert "lunch?" in item.text and "keep me out" not in item.text
    world.slack.messages[DESIGN][0] = _reacted(world.slack.messages[DESIGN][0])
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("optout", [_day_uri(DESIGN, day)])]


def test_a_reaction_seen_by_the_reply_round_removes_the_thread(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, backfill_days=60)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(days=20)
    ts = _thread(world, DESIGN, start, [start + timedelta(hours=1)])
    _turn(world, src, monkeypatch)
    assert _thread_uri(DESIGN, ts) in docs.written()
    _reacted(world.slack.threads[(DESIGN, ts)][0])  # the listing is not read again today
    world.slack.messages[DESIGN] = []
    for _ in range(4):
        world.advance(6 * 3600)
        _turn(world, src, monkeypatch)
    assert ("optout", [_thread_uri(DESIGN, ts)]) in docs.removals


# ---- exclusion rules ---------------------------------------------------------------------


def test_a_thread_rule_keeps_the_thread_out_on_its_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    out = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    kept = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    _rule(world, "r_1", "thread", {"channel_id": DESIGN, "thread_ts": out}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, kept)]
    assert _replies_read(world) == [kept]
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{out}"]


def test_a_participant_rule_on_a_listed_replier_reads_no_replies(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(reply_users=[BEN], reply_users_count=1)
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []


def test_a_listing_that_names_too_few_repliers_reads_the_replies_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose listing leaves out repliers is judged on the listing
    alone, or when its replies are read twice for one write."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    hidden = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    shown = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    for ts in (hidden, shown):
        world.slack.threads[(DESIGN, ts)][0].update(reply_users=[], reply_users_count=1)
    world.slack.threads[(DESIGN, shown)][1]["user"] = CAROL
    world.slack.users[CAROL] = {"id": CAROL, "real_name": "Carol", "profile": {}}
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, shown)]
    assert sorted(_replies_read(world)) == sorted([hidden, shown])


def test_an_unread_name_waits_when_a_rule_compares_emails(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    world.slack.threads[(DESIGN, ts)][0].update(reply_users=[BEN], reply_users_count=1)
    del world.slack.users[BEN]
    world.slack.queue("users.info", _server_error())
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=10)
    result = _turn(world, src, monkeypatch)
    assert docs.items == []
    assert result.waits[f"{DESIGN}/{ts}"][2] == "participants_unreadable"


def _server_error() -> Any:
    import httpx

    return httpx.Response(500, json={"ok": False})


def test_a_channel_day_drops_a_rule_s_messages_once_the_rule_is_an_hour_old(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a young rule drops a message the stored day may hold, when an older one
    keeps it, or when a day whose every message is dropped is removed as deleted."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "from ana"),
        _msg(day + timedelta(minutes=1), "from ben", BEN),
    ]
    _turn(world, src, monkeypatch)
    assert "from ben" in docs.items[-1][1].text
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=600)
    world.advance(900)
    young = _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and young.skipped >= 1
    world.rules = None
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=3700)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert "from ben" not in docs.items[-1][1].text and "from ana" in docs.items[-1][1].text
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{_ts(day + timedelta(minutes=1))}"]
    _rule(world, "r_2", "participant", {"slack_user_id": ANA}, age_s=3700)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("rule", [_day_uri(DESIGN, day)])]


def test_a_new_message_a_rule_drops_is_left_out_at_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [_msg(day, "from ana")]
    _turn(world, src, monkeypatch)
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=60)
    world.slack.messages[DESIGN].append(_msg(day + timedelta(minutes=1), "from ben", BEN))
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 1  # the kept set is unchanged: nothing written


def test_the_turn_state_keeps_the_returns_round(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    _turn(world, src, monkeypatch)
    detail = json.loads(world.store.states[src.name]["detail"])
    assert detail[source_sync_slack.RETURNS] == {"after": "", "started": "", "prev_started": ""}

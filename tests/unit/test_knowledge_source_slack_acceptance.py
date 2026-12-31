"""The behaviours of a `slack` source that the live acceptance pass checks
(`scripts/gates/slack_acceptance.py`) and no other stub test pinned, over the fakes of
`test_knowledge_source_slack` and `test_knowledge_source_sync_slack`: an add refused for
its token's scopes or a rate limit, a token changed after the add, a walk cut by a
restart, edits and deletions reaching Loom by the time the reflected fields say, the
opt-out reaction taken off or cleared, a thread's participants and their emails, and a
channel archived or renamed after it was read."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import parse_iso_aware
from server.core.ttl_cache import TtlCache
from server.knowledge.app import source_sync_slack
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.settings import settings
from tests.unit.slack_fake import SCOPES
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    _add,
    _added,
    _ran,
    _refusal,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_gate import REACTION, _reacted, _with_reactions
from tests.unit.test_knowledge_source_sync_slack import (
    ANA,
    BEN,
    DAY,
    _day_uri,
    _Docs,
    _drop_reply,
    _entry,
    _msg,
    _thread,
    _thread_uri,
    _ts,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs

# A message long before every read floor: Slack still shows history older than any copy,
# so a copy it stops listing was deleted, not cut off by its history's end.
LONG_AGO = timedelta(days=400)


def _edit(message: dict[str, Any], text: str, at: Any) -> None:
    message.update(text=text, edited={"user": message["user"], "ts": _ts(at)})


def _tombstone(message: dict[str, Any]) -> None:
    """A thread parent deleted in Slack while its replies stay."""
    message.update(subtype="tombstone", user="USLACKBOT", text="This message was deleted.")


def _texts(docs: _Docs) -> dict[str, str]:
    """The text each address holds now: its newest written version."""
    return {item.meta.address: item.text for _, item, _ in docs.items}


# ---- the token and its scopes, at the add and in a turn -----------------------------------


@pytest.mark.parametrize(
    ("scopes", "reason", "scope"),
    [
        (f"{SCOPES},chat:write", "scope_refused", "chat:write"),
        ("channels:read", "scope_missing", "channels:history"),
        (None, "scopes_unknown", ""),
    ],
)
def test_an_add_names_why_its_token_s_scopes_refuse_it_and_reads_no_channel(
    world: _World, scopes: str | None, reason: str, scope: str
) -> None:
    """Fails when a token whose `x-oauth-scopes` hold a scope outside the allowed list,
    lack a required one, or are not sent at all, reaches a channel check, or is refused
    without the reason and the scope `CREDENTIAL_REFUSED` names."""
    world.slack.scopes = scopes
    detail = _refusal(app.handle_knowledge_source_add(_add(dry_run=True, members_notified=False)))
    assert (detail["code"], detail["reason"], detail["scope"]) == (
        "CREDENTIAL_REFUSED",
        reason,
        scope,
    )
    assert world.slack.methods() == ["auth.test"] and world.store.rows == {}


def test_an_add_that_slack_rate_limits_answers_when_to_retry_and_writes_nothing(
    world: _World,
) -> None:
    world.slack.queue("conversations.info", httpx.Response(429, headers={"Retry-After": "30"}))
    detail = _refusal(app.handle_knowledge_source_add(_add()))
    assert (detail["code"], detail["reason"], detail["retry_after_s"]) == (
        "SOURCE_UNREACHABLE",
        "rate_limited",
        30,
    )
    assert world.store.rows == {} and world.store.states == {}


@pytest.mark.parametrize(
    "change",
    [{"scopes": f"{SCOPES},im:history"}, {"scopes": None}, {"enterprise": True}],
    ids=["scope_refused", "scopes_unknown", "org_install"],
)
def test_a_token_changed_after_the_add_ends_the_turn_at_its_check(
    world: _World, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
) -> None:
    """Fails when a turn reads a channel with a token that gained a scope outside the
    allowed list, no longer says its scopes, or whose app was installed again for a whole
    Enterprise org."""
    src = _added(world)
    for field, value in change.items():
        setattr(world.slack, field, value)
    result = _turn(world, src, monkeypatch)
    assert result.status == "credential_invalid" and world.slack.methods() == ["auth.test"]


# ---- a walk cut by a restart -------------------------------------------------------------


def _restart() -> None:
    """What a new process starts without: every process cache of the turn's module."""
    for cache in vars(source_sync_slack).values():
        if isinstance(cache, TtlCache):
            cache.clear()


def test_a_walk_cut_by_a_restart_goes_on_from_its_last_recorded_turn_writing_each_day_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a process that stops after a turn's writes and before the turn is
    recorded makes the next process write those days again, skip the days after them, or
    walk from the start: it goes on from the last recorded turn's place, with none of the
    turn module's caches, and the walk ends once, dated by its start."""
    src = _added(world)
    days = [(world.now[0] - timedelta(days=k)).replace(hour=12) for k in range(4, 14)]
    world.slack.messages[DESIGN] = [_msg(d, f"day {i}") for i, d in enumerate(days)]
    started = slack_domain.iso_second(world.now[0])
    _turn(world, src, monkeypatch, left=3)
    world.advance(900)
    _ran(world, src, monkeypatch, left=3)  # its writes land; the process stops before the record
    assert len(docs.written()) == 6
    _restart()
    for _ in range(4):
        world.advance(900)
        result = _turn(world, src, monkeypatch, left=3)
    assert docs.written() == [_day_uri(DESIGN, d) for d in days]
    assert not _entry(result)["before"] and _entry(result)["walked_at"] == started
    assert result.kind_state["slack_changes_reflected_at"] == started


# ---- edits and deletions -----------------------------------------------------------------


def _changes(world: _World, start: Any) -> dict[str, str]:
    """Three threads and a channel-day started at `start`, read; then the first thread's
    starter edited, the second's deleted with its reply kept, the third's first reply of
    two deleted, and the day's later message edited and its earlier one deleted. Each
    address by what it holds."""
    world.slack.messages[DESIGN] = [_msg(start - LONG_AGO, "long ago")]
    edited = _thread(world, DESIGN, start, [start + timedelta(minutes=5)])
    deleted = _thread(world, DESIGN, start + timedelta(minutes=10), [start + timedelta(minutes=20)])
    replies = [start + timedelta(minutes=35), start + timedelta(minutes=40)]
    trimmed = _thread(world, DESIGN, start + timedelta(minutes=30), replies)
    early = _msg(start + timedelta(hours=1), "lunch at noon")
    late = _msg(start + timedelta(hours=2), "standup moved", BEN)
    world.slack.messages[DESIGN] += [early, late]
    return {
        "edited": _thread_uri(DESIGN, edited),
        "deleted": _thread_uri(DESIGN, deleted),
        "trimmed": _thread_uri(DESIGN, trimmed),
        "day": _day_uri(DESIGN, start),
    }


def _change(world: _World, uris: dict[str, str]) -> None:
    by_ts = {m["ts"]: m for m in world.slack.messages[DESIGN]}
    edited, deleted, trimmed = (
        uris[k].rsplit("/", 1)[-1] for k in ("edited", "deleted", "trimmed")
    )
    _edit(by_ts[edited], "the plan, edited", world.now[0])
    _tombstone(by_ts[deleted])
    _drop_reply(world, DESIGN, trimmed, 0)
    threads = {edited, deleted, trimmed}
    day = sorted(m for m in by_ts if m not in threads and by_ts[m]["text"] != "long ago")
    _edit(by_ts[day[1]], "standup moved to ten", world.now[0])
    world.slack.messages[DESIGN].remove(by_ts[day[0]])


def _reflects(docs: _Docs, uris: dict[str, str]) -> bool:
    held = _texts(docs)
    return (
        "the plan, edited" in held[uris["edited"]]
        and "the plan" not in held[uris["deleted"]]
        and "reply 0" in held[uris["deleted"]]
        and "reply 0" not in held[uris["trimmed"]]
        and "reply 1" in held[uris["trimmed"]]
        and "standup moved to ten" in held[uris["day"]]
        and "lunch at noon" not in held[uris["day"]]
    )


def test_edits_and_deletions_of_the_last_two_days_reach_loom_at_the_next_turn(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    uris = _changes(world, DAY)
    _turn(world, src, monkeypatch)
    assert set(uris.values()) <= set(docs.written())
    _change(world, uris)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert _reflects(docs, uris)


def test_edits_and_deletions_older_than_two_days_reach_loom_by_the_channel_s_daily_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an older starter, reply or day message edited or deleted in Slack is
    still served after the channel's next daily read, or when `slack_changes_reflected_at`
    passes the change before the copies hold it."""
    src = _added(world)
    uris = _changes(world, (world.now[0] - timedelta(days=5)).replace(hour=9))
    _turn(world, src, monkeypatch)
    assert set(uris.values()) <= set(docs.written())
    world.advance(60)  # after the first walk's start, which it reflects
    changed_at = world.now[0]
    _change(world, uris)
    world.advance(900)
    reflected = ""
    for _ in range(settings.knowledge_source_sync_full_interval_seconds // 900):
        result = _turn(world, src, monkeypatch)
        reflected = result.kind_state["slack_changes_reflected_at"]
        at = parse_iso_aware(reflected)
        if at is not None and at >= changed_at:
            break
        world.advance(900)
    else:
        pytest.fail(f"slack_changes_reflected_at never passed the change: {reflected}")
    assert _reflects(docs, uris), reflected


@pytest.mark.parametrize(
    ("age", "field"),
    [
        (timedelta(days=4), "slack_reply_edits_reflected_at"),
        (timedelta(days=10), "slack_old_reply_edits_reflected_at"),
    ],
)
def test_a_reply_edit_is_held_by_the_time_its_reflected_field_passes_it(
    world: _World,
    docs: _Docs,
    monkeypatch: pytest.MonkeyPatch,
    age: timedelta,
    field: str,
) -> None:
    """Fails when a reply edited in a thread past the last two days, whose listing does not
    show it, is not written again by its reply round, or when the round's reflected field
    passes the edit while the copy still holds the old reply."""
    src = _added(world, backfill_days=30)
    start = world.now[0] - age
    ts = _thread(world, DESIGN, start, [start + timedelta(hours=1)])
    _turn(world, src, monkeypatch)
    uri = _thread_uri(DESIGN, ts)
    assert uri in docs.written()
    edited_at = world.now[0]
    _edit(world.slack.threads[(DESIGN, ts)][1], "reply 0, edited", edited_at)
    for _ in range(8):
        world.advance(900)
        at = parse_iso_aware(_turn(world, src, monkeypatch).kind_state[field])
        if at is not None and at >= edited_at:
            break
    else:
        pytest.fail(f"{field} never passed the edit")
    assert "reply 0, edited" in _texts(docs)[uri]


# ---- the opt-out reaction ----------------------------------------------------------------


def test_a_thread_whose_reaction_is_taken_off_comes_back_at_its_channel_s_next_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, start, [start + timedelta(minutes=5)])
    uri = _thread_uri(DESIGN, ts)
    _turn(world, src, monkeypatch)
    parent = world.slack.threads[(DESIGN, ts)][0]
    _reacted(parent)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("optout", [uri])] and uri not in docs.rows
    del parent["reactions"]
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.written() == [uri, uri] and uri in docs.rows


@pytest.mark.parametrize("age", [timedelta(hours=3), timedelta(days=5)], ids=["recent", "older"])
def test_clearing_the_reaction_reads_its_threads_at_their_channel_s_next_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, age: timedelta
) -> None:
    """Fails when a thread the reaction kept out stays out once the source's reaction is
    cleared: a recent one comes at the next turn, an older one by the next daily read."""
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - age
    ts = _thread(world, DESIGN, start, [start + timedelta(minutes=5)])
    _reacted(world.slack.threads[(DESIGN, ts)][0])
    _turn(world, src, monkeypatch)
    assert docs.items == []
    world.set_controls(src, optout_reaction="")
    turns = 0
    while not docs.items and turns < settings.knowledge_source_sync_full_interval_seconds // 900:
        world.advance(900)
        _turn(world, src, monkeypatch)
        turns += 1
    assert docs.written() == [_thread_uri(DESIGN, ts)]
    if age < timedelta(days=2):
        assert turns == 1  # every turn lists the last two days


# ---- participants ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scopes", "people"),
    [
        (SCOPES, [("Ana Lima", "a@x.io", True), ("Ben Ode", "b@x.io", False)]),
        (
            "channels:history,channels:read,users:read",
            [("Ana Lima", "", False), ("Ben Ode", "", False)],
        ),
    ],
)
def test_a_thread_names_who_wrote_in_it_with_the_emails_a_review_matches(
    world: _World,
    docs: _Docs,
    monkeypatch: pytest.MonkeyPatch,
    scopes: str,
    people: list[tuple[str, str, bool]],
) -> None:
    """Fails when a thread's starter or a replier is left off its participants, or their
    email is missing with `users:read.email` or present without it: a decision mined from
    the thread offers confirm to a signed-in person whose email is among the thread's
    (`decision_trust.review_offer`). Only the email Slack says the member confirmed is
    verified."""
    world.slack.users[ANA] |= {"is_email_confirmed": True}
    world.slack.users[BEN] = {"id": BEN, "real_name": "Ben Ode", "profile": {"email": "B@x.io"}}
    world.slack.scopes = scopes
    src = _added(world)
    _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    tm = item.turn_map
    assert [(p.name, p.email, p.email_verified) for p in tm.participants] == people
    assert tm.emails() == tuple(sorted(e for _, e, _ in people if e))


# ---- a channel changed after it was read -------------------------------------------------


def test_a_channel_archived_after_it_was_read_keeps_its_copies_and_reads_nothing_until_restored(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    first = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.channel(DESIGN, "design", archived=True)
    world.advance(900)
    archived = _turn(world, src, monkeypatch)
    entry = _entry(archived)
    assert archived.status == "ok"  # the pass's sync waits for a turn that ended ok
    assert (entry["status"], entry["stopped_at"]) == ("archived", "")
    assert not {"conversations.history", "conversations.replies"} & set(world.slack.methods())
    assert docs.removals == [] and docs.retired == [] and _thread_uri(DESIGN, first) in docs.rows
    world.slack.channel(DESIGN, "design")
    later = _thread(world, DESIGN, world.now[0], [world.now[0] + timedelta(minutes=1)])
    world.advance(900)
    assert _entry(_turn(world, src, monkeypatch))["status"] == "ok"
    assert docs.written()[-1] == _thread_uri(DESIGN, later)


def test_a_channel_renamed_after_it_was_read_is_named_anew_and_read_on(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel item renamed in Slack keeps its old name in the source's
    entry, or its next copy is written under the old name: the item names the channel by
    id, so reading goes on."""
    src = _added(world)
    _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.channel(DESIGN, "design-review")
    later = _thread(world, DESIGN, world.now[0], [world.now[0] + timedelta(minutes=1)])
    world.advance(900)
    written = len(docs.items)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and _entry(result)["name"] == "design-review"
    turn = docs.items[written:]
    assert _thread_uri(DESIGN, later) in [item.meta.address for _, item, _ in turn]
    for f, item, _ in turn:  # a copy the listing shows is written again under the new name
        assert item.metadata["source_channel_name"] == "design-review"
        assert f["name"].startswith("#design-review")

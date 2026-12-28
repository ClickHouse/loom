"""A chat source leaves the authors it excludes out of its copies: the posts whose metadata
marks them `loom_answer` by default, and any member or bot id an admin names; a thread such
a post started keeps the replies people wrote."""

from __future__ import annotations

import asyncio
import functools
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import slack as client
from server.core import ifc
from server.knowledge.domain import removals, slack
from server.knowledge.domain import source_controls as sc
from server.knowledge.domain.slack import ANSWER_APP_AUTHOR, ANSWER_APP_EVENT, Person

CID = "C0123ABCD"
AT = datetime(2031, 3, 4, 10, 0, tzinfo=UTC)
ANA, BEN = "U0123ABCD", "U0123ABCE"
PEOPLE = {ANA: Person(ANA, "Ana Lima"), BEN: Person(BEN, "Ben Ode")}
SID = "11111111-2222-4333-8444-555555555555"


def _msg(minutes: int, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    at = AT + timedelta(minutes=minutes)
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _app_post(minutes: int, text: str) -> dict[str, Any]:
    return _msg(
        minutes,
        text,
        user="U0APP0001",
        bot_id="B0APP0001",
        metadata={"event_type": ANSWER_APP_EVENT, "event_payload": {}},
    )


def _render(messages: list[dict[str, Any]], entries: tuple[str, ...]) -> slack.Rendered | None:
    ts = messages[0]["ts"]
    return slack.render(
        messages,
        item_type="slack_thread",
        channel_id=CID,
        channel_name="support",
        team_url="https://acme.chat.example.com/",
        thread_ts=ts,
        people=PEOPLE,
        drop=functools.partial(slack.excluded_author, entries=entries) if entries else None,
        starter=messages[0],
    )


def test_a_post_marked_loom_answer_is_left_out_by_default() -> None:
    post = _app_post(0, "Refunds take five days.")
    assert slack.excluded_author(post, (ANSWER_APP_AUTHOR,))
    assert sc.Controls(SID).exclude_authors == (ANSWER_APP_AUTHOR,)


def test_a_thread_the_app_started_keeps_the_replies_people_wrote() -> None:
    thread = [_app_post(0, "Refunds take five days."), _msg(1, "thanks", thread_ts=slack.ts_of(AT))]
    rendered = _render(thread, (ANSWER_APP_AUTHOR,))
    assert rendered is not None
    assert "Refunds take five days." not in rendered.text and "thanks" in rendered.text
    assert [t.author_kind for t in rendered.turn_map.turns] == ["person"]


def test_a_thread_only_the_app_wrote_is_not_written() -> None:
    assert _render([_app_post(0, "Refunds take five days.")], (ANSWER_APP_AUTHOR,)) is None


def test_an_empty_list_keeps_the_apps_post() -> None:
    rendered = _render([_app_post(0, "Refunds take five days.")], ())
    assert rendered is not None and "Refunds take five days." in rendered.text
    assert [t.author_kind for t in rendered.turn_map.turns] == ["bot"]


def test_a_named_member_or_bot_is_left_out() -> None:
    assert slack.excluded_author(_msg(0, "hi", BEN), (BEN,))
    assert slack.excluded_author({"bot_id": "B0BUILD01", "text": "ok"}, ("B0BUILD01",))
    assert not slack.excluded_author(_msg(0, "hi", ANA), (BEN,))
    # Without the `answer_app` entry, an app post is kept unless its ids are named.
    assert not slack.excluded_author(_app_post(0, "x"), (BEN,))


@pytest.mark.parametrize(
    ("authors", "readable"),
    [
        (["answer_app", "U0123ABCD"], True),
        ([], True),
        (["not valid!"], False),
        (["U1"] * 101, False),
        ("answer_app", False),
    ],
)
def test_a_stored_list_this_build_does_not_write_is_unreadable(
    authors: Any, readable: bool
) -> None:
    row = {
        "source_id": SID,
        "retention_days": 30,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 0,
        "optout_reaction": "",
        "secret_policy": "",
        "secret_allow_patterns": [],
        "exclude_authors": authors,
        "bot_threads_exclude": 0,
        "bot_threads_keep_channels": [],
        "bot_threads_keep_authors": [],
        "backfill_days": None,
        "disclosure": "",
        "version": 7,
    }
    if readable:
        stored = sc.decode_controls(row, kind="slack", source_id=SID)
        assert stored.controls.exclude_authors == tuple(authors)
    else:
        with pytest.raises(sc.ControlsUnreadable):
            sc.decode_controls(row, kind="slack", source_id=SID)


def test_history_and_replies_ask_for_message_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    async def page(token: str, method: str, params: dict[str, Any], cursor: str, limit: int):
        sent.append((method, dict(params)))
        return None

    monkeypatch.setattr(client, "_page", page)
    ts = slack.ts_of(AT)
    asyncio.run(client.history("fixture-token", CID, oldest=ts))
    asyncio.run(client.replies("fixture-token", CID, ts))
    assert [m for m, _ in sent] == ["conversations.history", "conversations.replies"]
    assert all(p["include_all_metadata"] == "true" for _, p in sent)


def _marks(*entries: str) -> str:
    """The entries as a removal records them."""
    return ",".join(sorted(slack.excluded_mark(e) for e in entries))


def test_a_thread_the_list_emptied_is_removed_naming_the_entries_that_emptied_it() -> None:
    from server.knowledge.app import source_sync_slack as sync

    t: Any = SimpleNamespace(optout="", exclude_authors=(ANSWER_APP_AUTHOR, BEN, "B0OTHER01"))
    thread = [_app_post(0, "Refunds take five days."), _msg(1, "Thanks", BEN)]
    named = ("excluded_author", _marks(BEN, ANSWER_APP_AUTHOR))
    assert sync._empty_cause(t, thread, None) == named
    assert BEN not in named[1]  # a member id names a person: only its digest is kept
    assert sync._empty_cause(t, thread, AT - timedelta(days=1)) == named
    # Only the messages retention keeps name entries.
    assert sync._empty_cause(t, thread, AT + timedelta(seconds=30)) == (
        "excluded_author",
        _marks(BEN),
    )
    # Nothing left to write at the store, or nothing retention keeps: as before.
    assert sync._empty_cause(t, [], None) == ("store_deleted", "")
    assert sync._empty_cause(t, thread, AT + timedelta(days=1)) == ("retention", "")
    assert removals.MECHANISM_OF_CAUSE["excluded_author"] == "privacy_exclusion"


def test_a_message_names_each_entry_that_leaves_it_out() -> None:
    post = _app_post(0, "x")
    assert slack.excluding_entries(post, (ANSWER_APP_AUTHOR, "B0APP0001")) == {
        ANSWER_APP_AUTHOR,
        "B0APP0001",
    }
    assert slack.excluding_entries(post, (BEN,)) == frozenset()
    named = slack.excluded_by([post, _msg(1, "ok", BEN)], (BEN, "B0APP0001"))
    assert named == _marks("B0APP0001", BEN)
    assert slack.excluded_mark(ANSWER_APP_AUTHOR) == ANSWER_APP_AUTHOR
    assert slack.excluded_mark(BEN) == hashlib.sha256(BEN.encode()).hexdigest()


@pytest.mark.parametrize("ready", [True, False])
def test_a_turn_leaves_authors_out_only_once_every_process_stores_author_kinds(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    from server.knowledge.app import source_sync_slack as sync

    async def fleet(migration: int) -> bool:
        assert migration == ifc.PROVENANCE_MIGRATION
        return ready

    monkeypatch.setattr(sync, "fleet_at_cached", fleet)
    gate: Any = SimpleNamespace(controls=sc.Controls(SID))
    got = asyncio.run(sync._excluded_authors(gate))
    assert got == ((ANSWER_APP_AUTHOR,) if ready else ())


@pytest.mark.parametrize(
    ("authors", "verdict"),
    [
        ((ANSWER_APP_AUTHOR, BEN), "remove"),
        ((ANSWER_APP_AUTHOR, BEN, ANA), "remove"),
        # The list still leaves authors out, but no longer the one who wrote the thread.
        ((ANSWER_APP_AUTHOR, ANA), "cancel"),
        ((), "cancel"),
    ],
)
def test_a_released_hold_removes_a_thread_while_the_list_still_names_its_authors(
    monkeypatch: pytest.MonkeyPatch, authors: tuple[str, ...], verdict: str
) -> None:
    from server.knowledge.app import slack_release, source_controls

    async def controls_of(src: Any) -> sc.Controls:
        return sc.Controls(SID, exclude_authors=authors)

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    src: Any = SimpleNamespace(active=True, kind="slack")
    record: Any = SimpleNamespace(removal_id="r1", rule_id=_marks(BEN, ANSWER_APP_AUTHOR))
    unnamed: Any = SimpleNamespace(removal_id="r2", rule_id="")
    assert asyncio.run(slack_release.excluded_author(src, [record, unnamed])) == {
        "r1": verdict,
        "r2": "cancel",
    }
    assert asyncio.run(slack_release.excluded_author(None, [record])) == {"r1": "remove"}

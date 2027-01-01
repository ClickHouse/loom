"""A chat source's bot thread rule: off by default, it leaves out each thread whose every
message a bot wrote, unless it keeps the thread's channel or one of its authors. Set by a
namespace admin through `knowledge.source.update` once every live replica stores it, shown
to admins, refused on another kind, and read fail-closed like the other controls."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import LoomServerError, OverloadedError
from server.knowledge.api.models_sources import KnowledgeSourceBotThreads
from server.knowledge.app import sources as app
from server.knowledge.domain import slack
from server.knowledge.domain import source_controls as sc
from server.knowledge.domain.slack import ANSWER_APP_EVENT, BOT_THREAD_MARK, Person
from server.knowledge.domain.source_controls import BotThreads, Controls
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_knowledge_sources import _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixtures
from tests.unit.test_writes_screening import _chat_source, _update
from tests.unit.test_writes_screening import controls as controls
from tests.unit.test_writes_screening import provenance_fleet as provenance_fleet

SID = "11111111-2222-4333-8444-555555555555"
CID, OTHER = "C0123ALRT", "C0123TALK"
AT = datetime(2031, 3, 4, 10, 0, tzinfo=UTC)
ANA = "U0123ABCD"  # a person
ALERTS, ALERTS_BOT = "U0ALERTS1", "B0ALERTS1"  # an alerting app's member and bot ids
PEOPLE = {ANA: Person(ANA, "Ana Lima"), ALERTS: Person(ALERTS, "alerts", non_human=True)}


def _msg(minutes: int, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    at = AT + timedelta(minutes=minutes)
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _alert(minutes: int, text: str = "disk full on db-1") -> dict[str, Any]:
    return _msg(minutes, text, ALERTS, bot_id=ALERTS_BOT)


def _rendered(messages: list[dict[str, Any]]) -> slack.Rendered:
    rendered = slack.render(
        messages,
        item_type="slack_thread",
        channel_id=CID,
        channel_name="alerts",
        team_url="https://acme.chat.example.com/",
        thread_ts=messages[0]["ts"],
        people=PEOPLE,
        starter=messages[0],
    )
    assert rendered is not None
    return rendered


def _row(**over: Any) -> dict[str, Any]:
    """The controls row the store builds for a source whose rule keeps `CID` and two
    authors, with `over` written over its columns."""
    from server.knowledge.store import source_controls as store

    rule = BotThreads(
        True,
        keep_channels=(CID,),
        keep_authors=(ALERTS_BOT, ANA),
        keep_channel_prefixes=("alerts-",),
    )
    src = KnowledgeSource(org="o", namespace="n", name="chat", kind="slack", source_id=SID)
    row = store.controls_row(src, Controls(SID, bot_threads=rule), "", actor="ana", version=3)
    return {**row, **over}


# ---- what a bot-only thread is -------------------------------------------------------


@pytest.mark.parametrize(
    ("messages", "bot_only"),
    [
        ([_alert(0), _alert(1, "still firing")], True),
        # A webhook names no member, and a member the directory says is a bot is one.
        ([{"type": "message", "subtype": "bot_message", "ts": slack.ts_of(AT), "text": "x"}], True),
        ([_msg(0, "deploy done", ALERTS)], True),
        ([_alert(0), _msg(1, "looking")], False),
        ([_msg(0, "is db-1 down?"), _alert(1)], False),
    ],
    ids=["alerts", "webhook", "bot_member", "a_person_replied", "a_person_asked"],
)
def test_a_thread_is_bot_only_when_every_turn_is_a_bots(
    messages: list[dict[str, Any]], bot_only: bool
) -> None:
    assert slack.bot_written(_rendered(messages)) is bot_only


def test_the_rule_keeps_a_thread_by_its_channel_or_an_author_named_as_exclude_authors_names_one() -> (
    None
):
    thread = [_alert(0), _alert(1)]
    assert BotThreads().keeps(OTHER, "talk", thread)  # off by default
    assert Controls(SID).bot_threads == BotThreads()
    rule = BotThreads(True, keep_channels=(CID,), keep_authors=(ALERTS_BOT,))
    assert rule.keeps(CID, "alerts", [_msg(0, "x", "U0OTHER01", bot_id="B0OTHER01")])
    assert rule.keeps(OTHER, "talk", thread)
    assert BotThreads(True, keep_authors=(ALERTS,)).keeps(OTHER, "talk", thread)  # member id
    assert not rule.keeps(OTHER, "talk", [_msg(0, "x", "U0OTHER01", bot_id="B0OTHER01")])
    marked = _msg(0, "Refunds take five days.", "U0APP0001", bot_id="B0APP0001")
    marked["metadata"] = {"event_type": ANSWER_APP_EVENT, "event_payload": {}}
    assert BotThreads(True, keep_authors=("answer_app",)).keeps(OTHER, "talk", [marked])


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("alerts-db-1", True),
        ("alerts-", True),  # the prefix alone is a name that starts with it
        ("Alerts-DB-1", True),  # matched casefolded
        ("ops-db", True),  # any of the prefixes
        ("alerts", False),  # shorter than the prefix
        ("db-alerts-1", False),  # a prefix, not a part of the name
        ("design", False),
        ("", False),  # a name the sync does not know matches none
    ],
)
def test_the_rule_keeps_a_thread_of_a_channel_whose_name_starts_with_a_kept_prefix(
    name: str, kept: bool
) -> None:
    """Fails when a bot-only thread of a channel named with a kept prefix is left out, or
    when one of a channel whose name is unknown, or only holds the prefix past its start,
    is kept."""
    thread = [_alert(0), _alert(1)]
    rule = BotThreads(True, keep_channel_prefixes=("alerts-", "ops-"))
    assert rule.keeps(OTHER, name, thread) is kept
    assert rule.keeps_channel(OTHER, name) is kept
    assert BotThreads(keep_channel_prefixes=("alerts-",)).keeps(OTHER, "", thread)  # rule off


# ---- the stored rule -------------------------------------------------------------------


def test_a_stored_rule_reads_back_as_written() -> None:
    """Fails when a controls row the store builds drops or reshapes the rule: a later
    write of any other control would turn it off."""
    from server.knowledge.store import source_controls as store

    rule = BotThreads(
        True,
        keep_channels=(CID, "G0123PRIV"),
        keep_authors=(ALERTS_BOT, ANA),
        keep_channel_prefixes=("alerts-", "ops-"),
    )
    src = KnowledgeSource(org="o", namespace="n", name="chat", kind="slack", source_id=SID)
    row = store.controls_row(src, Controls(SID, bot_threads=rule), "", actor="ana", version=4)
    assert (
        row["bot_threads_exclude"],
        row["bot_threads_keep_channels"],
        row["bot_threads_keep_authors"],
        row["bot_threads_keep_channel_prefixes"],
    ) == (1, [CID, "G0123PRIV"], [ALERTS_BOT, ANA], ["alerts-", "ops-"])
    stored = sc.decode_controls({**row, "version": 4}, kind="slack", source_id=SID)
    assert stored.controls == Controls(SID, bot_threads=rule) and stored.version == 4


@pytest.mark.parametrize(
    ("over", "kind"),
    [
        ({"bot_threads_exclude": 2}, "slack"),
        ({"bot_threads_keep_channels": ["D0123DIRECT"]}, "slack"),  # a direct conversation
        ({"bot_threads_keep_channels": "C0123ALRT"}, "slack"),
        ({"bot_threads_keep_authors": ["not valid!"]}, "slack"),
        ({"bot_threads_keep_authors": ["U1"] * 101}, "slack"),
        ({"bot_threads_keep_channel_prefixes": ["Alerts-"]}, "slack"),  # not casefolded
        ({"bot_threads_keep_channel_prefixes": [""]}, "slack"),
        ({"bot_threads_keep_channel_prefixes": ["on call"]}, "slack"),
        ({"bot_threads_keep_channel_prefixes": ["#alerts-"]}, "slack"),
        ({"bot_threads_keep_channel_prefixes": ["x" * 81]}, "slack"),
        ({"bot_threads_keep_channel_prefixes": ["ops-"] * 101}, "slack"),
        ({"bot_threads_keep_channel_prefixes": "alerts-"}, "slack"),
        ({"bot_threads_keep_channels": [], "bot_threads_keep_authors": []}, "gdrive"),
        ({}, "gdrive"),  # a kind this build applies no rule to
        ({"bot_threads_exclude": 0}, "gdrive"),
    ],
)
def test_a_rule_this_build_does_not_write_is_unreadable(over: dict[str, Any], kind: str) -> None:
    """Fails when a rule this build would not store reads as the defaults: a reader
    taking it for "off" would copy the threads an admin asked to leave out."""
    with pytest.raises(sc.ControlsUnreadable):
        sc.decode_controls(_row(**over), kind=kind, source_id=SID)


@pytest.mark.parametrize(
    "column", ["bot_threads_keep_authors", "bot_threads_keep_channel_prefixes"]
)
def test_a_row_without_the_columns_is_unreadable(column: str) -> None:
    row = _row()
    del row[column]
    with pytest.raises(sc.ControlsUnreadable):
        sc.decode_controls(row, kind="slack", source_id=SID)
    off = _row(
        bot_threads_exclude=0,
        bot_threads_keep_channels=[],
        bot_threads_keep_authors=[],
        bot_threads_keep_channel_prefixes=[],
    )
    assert (
        sc.decode_controls(off, kind="gdrive", source_id=SID).controls.bot_threads == BotThreads()
    )


def test_the_gate_names_its_migration_file() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    assert (migrations / f"{sc.BOT_THREADS_MIGRATION}_bot_thread_controls.sql").is_file()
    prefixes = f"{sc.BOT_THREAD_PREFIXES_MIGRATION}_bot_thread_channel_prefixes.sql"
    assert (migrations / prefixes).is_file()
    assert sc.BOT_THREAD_PREFIXES_MIGRATION > sc.BOT_THREADS_MIGRATION


# ---- setting it --------------------------------------------------------------------------

RULE = {"exclude": True, "keep_channels": [CID, CID], "keep_authors": [ALERTS_BOT]}


def test_an_admin_sets_a_chat_source_s_rule_once_every_replica_stores_it(
    fake: _Store, controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    src = _chat_source(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE)))
    want = BotThreads(True, keep_channels=(CID,), keep_authors=(ALERTS_BOT,))
    assert (controls[-1].source_id, controls[-1].bot_threads) == (src.source_id, want)
    assert provenance_fleet["asked"][-1] == sc.BOT_THREADS_MIGRATION
    # The other controls are carried, and the same rule writes nothing.
    assert controls[-1].exclude_authors == Controls(SID).exclude_authors
    asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE)))
    assert len(controls) == 1
    # A sent rule replaces the stored one whole.
    asyncio.run(app.handle_knowledge_source_update(_update(bot_threads={"exclude": False})))
    assert controls[-1].bot_threads == BotThreads()


def test_the_rule_waits_for_every_replica_to_store_it(
    fake: _Store, controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    """Fails when the rule is written while a replica still runs a build whose controls
    writes leave its columns to their defaults."""
    _chat_source(fake)
    provenance_fleet["ready"] = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE)))
    assert e.value.extra["reason"] == "rollout_incomplete" and controls == []


def test_an_admin_sets_channel_prefixes_once_every_replica_stores_them(
    fake: _Store, controls: list[Controls], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the prefixes are stored in another form than the rule matches them
    (casefolded, each once), or while a replica still runs a build whose controls writes
    leave their column to its default; a rule without prefixes waits only for the rule's
    own migration."""
    from server.auth import machines

    asked: list[int] = []
    ready = {sc.BOT_THREADS_MIGRATION}

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return migration in ready

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    _chat_source(fake)
    sent = {"exclude": True, "keep_channel_prefixes": [" Alerts-", "alerts-", "OPS-"]}
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=sent)))
    assert e.value.extra["reason"] == "rollout_incomplete" and controls == []
    assert sc.BOT_THREAD_PREFIXES_MIGRATION in asked
    asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE)))
    assert controls[-1].bot_threads.keep_channel_prefixes == ()
    ready.add(sc.BOT_THREAD_PREFIXES_MIGRATION)
    asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=sent)))
    assert controls[-1].bot_threads == BotThreads(True, keep_channel_prefixes=("alerts-", "ops-"))


def test_another_kind_refuses_the_rule(
    controls: list[Controls], provenance_fleet: dict[str, Any]
) -> None:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE)))
    assert (e.value.status_code, e.value.extra["reason"]) == (422, "bot_threads")
    assert controls == [] and provenance_fleet["asked"] == []


def test_the_rule_is_set_in_its_own_call(fake: _Store, controls: list[Controls]) -> None:
    _chat_source(fake)
    with pytest.raises(LoomServerError) as e:
        asyncio.run(app.handle_knowledge_source_update(_update(bot_threads=RULE, paused=True)))
    assert (e.value.status_code, e.value.extra["reason"]) == (422, "screening_alone")
    assert controls == []


@pytest.mark.parametrize(
    "rule",
    [
        {"exclude": True, "keep_channels": ["D0123DIRECT"]},
        {"exclude": True, "keep_channels": ["C0123ALRT"] * 101},
        {"exclude": True, "keep_authors": ["not valid!"]},
        {"exclude": True, "skip": True},
        {"exclude": True, "keep_channel_prefixes": [""]},
        {"exclude": True, "keep_channel_prefixes": ["  "]},
        {"exclude": True, "keep_channel_prefixes": ["on call"]},
        {"exclude": True, "keep_channel_prefixes": ["#alerts-"]},
        {"exclude": True, "keep_channel_prefixes": ["x" * 81]},
        {"exclude": True, "keep_channel_prefixes": ["ops-"] * 101},
        {"exclude": True, "keep_channel_prefixes": [7]},
        # Whitespace to the stored-form check though not to the pattern's engine: a prefix
        # stored past the model would make the source's controls unreadable.
        {"exclude": True, "keep_channel_prefixes": ["a\x1cb"]},
        {"exclude": True, "keep_channel_prefixes": ["a\x1fb"]},
        # 41 characters sent, 82 once casefolded: the bound is on the stored form.
        {"exclude": True, "keep_channel_prefixes": ["\u00df" * 41]},
    ],
)
def test_a_rule_past_its_bounds_is_refused_before_the_handler(rule: dict[str, Any]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        KnowledgeSourceBotThreads.model_validate(rule)


def test_channel_prefixes_are_taken_casefolded_without_surrounding_spaces() -> None:
    """Fails when a prefix is stored in a form the stored-form check refuses or the match
    does not compare: `lower` turns a final capital sigma into a final small one, which
    no channel name that goes on after it starts with once folded."""
    sent = {"exclude": True, "keep_channel_prefixes": [" Alerts-", "OPS-", "x" * 80, "ΑΣ"]}
    rule = KnowledgeSourceBotThreads.model_validate(sent)
    assert rule.keep_channel_prefixes == ["alerts-", "ops-", "x" * 80, "ασ"]
    stored = app._bot_threads(rule)
    sc._check_bot_threads(stored, "slack")  # the stored-form check reads it back
    assert stored.keeps_channel(OTHER, "ΑΣΔ-db") and stored.keeps_channel(OTHER, "ΑΣ")
    with pytest.raises(sc.ControlsUnreadable):
        sc._check_bot_threads(BotThreads(True, keep_channel_prefixes=("ας",)), "slack")


def test_the_audit_counts_the_stored_lists_and_names_no_id() -> None:
    rule = {**RULE, "keep_channel_prefixes": ["alerts-", "Alerts-"]}
    assert app._screening_audit(_update(bot_threads=rule)) == {
        "bot_threads_exclude": True,
        "bot_threads_keep_channel_count": 1,  # the repeated channel is stored once
        "bot_threads_keep_author_count": 1,
        "bot_threads_keep_channel_prefix_count": 1,  # as is the repeated prefix
    }


def test_an_agent_cannot_send_the_rule_over_mcp() -> None:
    from server.knowledge.api.ops_sources import _update_person_fields
    from server.transport.mcp_op import _PERSON_FIELD_INSTEAD

    assert _update_person_fields(_update(bot_threads=RULE)) == ("bot_threads",)
    assert "bot_threads:=" in _PERSON_FIELD_INSTEAD["bot_threads"]


# ---- showing it --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "admin", "shown"),
    [
        (
            "slack",
            True,
            {
                "exclude": True,
                "keep_channels": [CID],
                "keep_authors": [ALERTS_BOT],
                "keep_channel_prefixes": ["alerts-"],
            },
        ),
        ("slack", False, None),
        ("gdrive", True, None),
    ],
)
def test_a_chat_source_s_rule_is_shown_to_admins(
    kind: str, admin: bool, shown: dict[str, Any] | None
) -> None:
    from server.knowledge.app import source_controls

    src = KnowledgeSource(org="o", namespace="n", name="chat", kind=kind, source_id=SID)
    row = _row(bot_threads_keep_authors=[ALERTS_BOT]) if kind == "slack" else None
    view = source_controls._view(src, row, [], None, 0, "", admin=admin, counted=True, check=None)
    assert view.bot_threads == shown and view.fields()["bot_threads"] == shown


# ---- applying it -------------------------------------------------------------------------


@pytest.mark.parametrize("ready", [True, False])
def test_a_turn_applies_the_rule_only_once_every_process_stores_it(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """Fails when a turn leaves threads out while a build that copies them may also take
    the source's turns: the two would take turns removing and writing them."""
    from server.knowledge.app import source_sync_slack as sync

    asked: list[int] = []

    async def fleet(migration: int) -> bool:
        asked.append(migration)
        return ready

    monkeypatch.setattr(sync, "fleet_at_cached", fleet)
    rule = BotThreads(True, keep_channels=(CID,))
    gate: Any = SimpleNamespace(controls=Controls(SID, bot_threads=rule))
    assert asyncio.run(sync._bot_threads(gate)) == (rule if ready else BotThreads())
    assert asked == [sc.BOT_THREADS_MIGRATION]
    # An off rule asks nothing.
    asked.clear()
    off: Any = SimpleNamespace(controls=Controls(SID))
    assert asyncio.run(sync._bot_threads(off)) == BotThreads()
    assert asked == []


@pytest.mark.parametrize("ready", [True, False])
def test_a_turn_keeps_channels_by_prefix_only_once_every_process_stores_the_prefixes(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """Fails when a turn keeps bot threads by a channel's name while a build that reads no
    prefixes may also take the source's turns and leaves them out: the two would take
    turns writing and removing them. The rest of the rule applies either way."""
    from server.knowledge.app import source_sync_slack as sync

    asked: list[int] = []

    async def fleet(migration: int) -> bool:
        asked.append(migration)
        return ready or migration < sc.BOT_THREAD_PREFIXES_MIGRATION

    monkeypatch.setattr(sync, "fleet_at_cached", fleet)
    rule = BotThreads(True, keep_channels=(CID,), keep_channel_prefixes=("alerts-",))
    gate: Any = SimpleNamespace(controls=Controls(SID, bot_threads=rule))
    applied = asyncio.run(sync._bot_threads(gate))
    assert applied == (rule if ready else BotThreads(True, keep_channels=(CID,)))
    assert asked == [sc.BOT_THREADS_MIGRATION, sc.BOT_THREAD_PREFIXES_MIGRATION]


def test_a_turn_judges_a_channel_by_the_name_its_lookup_read_and_an_unknown_one_by_none() -> None:
    """Fails when a turn keeps or leaves out a channel's bot threads by a name other than
    the one the turn's channel lookup stored in its entry (a rename then keeps or stops
    keeping it from that turn), or when a channel whose name is not known matches a prefix
    through the channel id a title falls back to."""
    from server.knowledge.app import source_sync_slack as sync

    rendered = _rendered([_alert(0), _alert(1)])
    messages = [_alert(0), _alert(1)]
    rule = BotThreads(True, keep_channel_prefixes=("alerts-", "c0123"))
    t: Any = SimpleNamespace(bot_threads=rule, entries={OTHER: {"name": "talk"}})
    t.channel_name = lambda cid: sync._Turn.channel_name(t, cid)
    assert sync._bot_only(t, OTHER, messages, rendered)
    t.entries[OTHER]["name"] = "alerts-db-1"  # renamed: the next lookup reads the name
    assert not sync._bot_only(t, OTHER, messages, rendered)
    t.entries[OTHER]["name"] = ""  # a lookup that read no name
    assert sync._bot_only(t, OTHER, messages, rendered)
    t.entries = {}  # a channel the turn holds no entry of
    assert sync._bot_only(t, OTHER, messages, rendered)


def test_a_thread_left_out_is_read_again_once_its_channel_is_kept_by_its_name() -> None:
    """Fails when a thread left out while its channel's name matched no prefix is still
    taken as left out after a rename that matches one: it would not be copied until a
    reply, though the rule keeps every thread of the channel now."""
    from server.knowledge.app import source_sync_slack as sync

    item = f"{OTHER}/{slack.ts_of(AT)}"
    rule = BotThreads(True, keep_channel_prefixes=("alerts-",))
    t: Any = SimpleNamespace(
        bot_threads=rule,
        entries={OTHER: {"name": "talk"}},
        bot_left_out={item: sync._LeftOut("r1")},
        held=SimpleNamespace(covers=lambda name, uri: False),
        src=SimpleNamespace(name="chat"),
        cutoff=lambda: None,
    )
    t.channel_name = lambda cid: sync._Turn.channel_name(t, cid)
    f = {"id": item, "modifiedTime": "r1"}
    assert sync._left_out_unchanged(t, f, "uri", None, AT)
    t.entries[OTHER]["name"] = "alerts-db-1"
    assert not sync._left_out_unchanged(t, f, "uri", None, AT)
    assert t.bot_left_out == {}


def test_threads_left_out_are_kept_down_to_their_channel_s_walk_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread left out at or above its channel's walk floor is dropped (the
    daily walk would fetch it again each day), when one below the floor or of a channel
    the source no longer holds is kept, when a channel the turn did not resolve loses its
    entries, or when the bound drops a thread that started later before one that started
    first, or leaves the dropped threads uncounted."""
    from server.knowledge.app import source_sync_slack as sync
    from server.settings import settings

    monkeypatch.setattr(sync, "_walk_floor", lambda t, cid: AT - timedelta(days=30))
    ts = {age: slack.ts_of(AT - timedelta(days=age)) for age in (1, 10, 29, 31)}
    unresolved = f"{CID}/{ts[31]}"  # a followed channel whose follow listing failed
    t: Any = SimpleNamespace(
        bot_threads=BotThreads(True),
        items={OTHER: {}},
        entries={OTHER: {}, CID: {}},
        result=SimpleNamespace(kind_state={sync.BOT_THREADS_FORGOTTEN: 0}),
        bot_left_out={
            **{f"{OTHER}/{ts[age]}": sync._LeftOut(f"r{age}") for age in ts},
            unresolved: sync._LeftOut("rc"),
            f"C0123GONE/{ts[1]}": sync._LeftOut("r"),  # a channel the source no longer holds
        },
    )
    kept = {f"{OTHER}/{ts[age]}": f"r{age}" for age in (1, 10, 29)}
    assert sync._left_out_state(t) == kept | {unresolved: "rc"}
    assert t.result.kind_state[sync.BOT_THREADS_FORGOTTEN] == 0
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    assert sync._left_out_state(t) == {f"{OTHER}/{ts[age]}": f"r{age}" for age in (1, 10)}
    assert t.result.kind_state[sync.BOT_THREADS_FORGOTTEN] == 2
    t.bot_threads = BotThreads()
    assert sync._left_out_state(t) == {}


def test_threads_left_out_are_read_again_under_other_lists() -> None:
    """Fails when a thread left out under other keep lists, excluded authors or retention
    is still taken as left out: a kept author or a person's message the new retention
    keeps would never be read."""
    from server.knowledge.app import source_sync_slack as sync

    rule = BotThreads(True, keep_channels=(CID,))
    lists = sync._lists_key(rule, ("answer_app",), 0)
    detail = {sync.BOT_THREADS_SEEN: {f"{OTHER}/1.0": "r1"}, sync.BOT_THREADS_LISTS: lists}
    assert sync._left_out_before(detail, rule, lists) == {f"{OTHER}/1.0": sync._LeftOut("r1")}
    others = [
        sync._lists_key(BotThreads(True, keep_channels=(CID, OTHER)), ("answer_app",), 0),
        sync._lists_key(rule, (), 0),
        sync._lists_key(rule, ("answer_app",), 30),
    ]
    for other in others:
        assert other != lists and sync._left_out_before(detail, rule, other) == {}
    assert sync._left_out_before(detail, BotThreads(), lists) == {}


def test_a_left_out_thread_judged_uncut_is_stored_in_a_form_an_older_reader_skips() -> None:
    """Fails when an entry judged with the messages a legal hold kept from the retention cut
    loses that mark across turns, when an entry judged otherwise is stored in another form
    than its revision, or when a form this build does not write is read as an entry. A
    reader that takes only revisions skips the marked form, so it reads that thread again
    rather than misread it."""
    from server.knowledge.app import source_sync_slack as sync

    rule = BotThreads(True)
    lists = sync._lists_key(rule, (), 1)
    stored = {
        f"{OTHER}/1.0": "r1",
        f"{OTHER}/2.0": {"revision": "r2", "uncut": True},
        f"{OTHER}/3.0": 3,
        f"{OTHER}/4.0": {"uncut": True},
    }
    detail = {sync.BOT_THREADS_SEEN: stored, sync.BOT_THREADS_LISTS: lists}
    read = sync._left_out_before(detail, rule, lists)
    assert read == {f"{OTHER}/1.0": sync._LeftOut("r1"), f"{OTHER}/2.0": sync._LeftOut("r2", True)}
    assert {item: e.stored_form() for item, e in read.items()} == {
        f"{OTHER}/1.0": "r1",
        f"{OTHER}/2.0": {"revision": "r2", "uncut": True},
    }
    # A reader that takes only revisions (`isinstance(value, str)`) skips the marked entry.
    assert not isinstance(read[f"{OTHER}/2.0"].stored_form(), str)


def test_the_left_out_threads_are_a_map_keyed_by_document() -> None:
    """Fails when the left-out threads go into the sync state's head: under the Postgres
    authority every turn would write the whole map, not the entries it changed. An entry
    of either form reads back as written."""
    from server.knowledge.app import source_sync_slack as sync
    from server.knowledge.store import sources as sources_store

    seen = {f"{OTHER}/1.0": "r1", f"{OTHER}/2.0": {"revision": "r2", "uncut": True}}
    row = sources_store.state_row(
        SID, "", {sync.BOT_THREADS_SEEN: seen, sync.BOT_THREADS_LISTS: "d"}
    )
    assert list(row.members) == [sync.BOT_THREADS_SEEN]
    assert json.loads(row.detail) == {sync.BOT_THREADS_LISTS: "d"}
    members = [(name, text) for name, held in row.members.items() for text in held.values()]
    read = json.loads(sources_store.spliced(row.detail, members))
    assert read == {sync.BOT_THREADS_SEEN: seen, sync.BOT_THREADS_LISTS: "d"}


# ---- a removal a hold deferred -----------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "ready", "verdict"),
    [
        (BotThreads(True), True, "remove"),
        (BotThreads(True, keep_channels=(OTHER,)), True, "remove"),
        (BotThreads(True, keep_channels=(CID,)), True, "cancel"),  # its channel is kept now
        (BotThreads(), True, "cancel"),  # the rule is off
        (BotThreads(True), False, "keep"),  # an older build may still copy the thread
    ],
)
def test_a_released_hold_removes_a_bot_thread_while_the_rule_still_leaves_it_out(
    monkeypatch: pytest.MonkeyPatch, rule: BotThreads, ready: bool, verdict: str
) -> None:
    from server.knowledge.app import slack_release, source_controls

    async def controls_of(src: Any) -> Controls:
        return Controls(SID, bot_threads=rule)

    async def fleet(migration: int) -> bool:
        assert migration == sc.BOT_THREADS_MIGRATION
        return ready

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(slack_release, "fleet_at_cached", fleet)
    src: Any = SimpleNamespace(active=True, kind="slack")
    uri = slack.thread_address("T0123TEAM", CID, slack.ts_of(AT))
    record: Any = SimpleNamespace(removal_id="r1", rule_id=BOT_THREAD_MARK, source_uri=uri)
    assert asyncio.run(slack_release.excluded_author(src, [record])) == {"r1": verdict}


@pytest.mark.parametrize(
    ("entries", "prefixes_live", "verdict"),
    [
        ({CID: {"name": "alerts-db-1"}}, True, "cancel"),  # its channel's name is kept
        ({CID: {"name": "design"}}, True, "remove"),
        ({CID: {"name": ""}}, True, "remove"),  # a name not known matches none
        ({}, True, "remove"),
        ({CID: {"name": "alerts-db-1"}}, False, "remove"),  # a build reads no prefixes
        (None, True, "keep"),  # the sync state could not be read
        ("no map", True, "keep"),  # a state that holds no channel map names no channel
    ],
)
def test_a_released_hold_judges_a_bot_thread_by_its_channel_s_current_name(
    monkeypatch: pytest.MonkeyPatch,
    entries: dict[str, Any] | str | None,
    prefixes_live: bool,
    verdict: str,
) -> None:
    """Fails when a released hold removes a bot thread whose channel the rule now keeps by
    its name, keeps one whose channel's name is unknown or matches no prefix, or decides
    one on a sync state it could not read or that holds no channel map."""
    from server.knowledge.app import slack_release, source_controls
    from server.knowledge.store import sources as sources_store

    rule = BotThreads(True, keep_channel_prefixes=("alerts-",))

    async def controls_of(src: Any) -> Controls:
        return Controls(SID, bot_threads=rule)

    async def fleet(migration: int) -> bool:
        return prefixes_live or migration < sc.BOT_THREAD_PREFIXES_MIGRATION

    async def read_states(org: str, ns: str, ids: dict[str, str]) -> dict[str, Any]:
        if entries is None:
            raise RuntimeError("store unreachable")
        assert (ns, ids) == ("n", {"chat": SID})  # a namespace source's row
        detail = {"last_status": "ok"} if entries == "no map" else {"slack_channels": entries}
        return {"chat": {"detail": json.dumps(detail)}}

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(slack_release, "fleet_at_cached", fleet)
    monkeypatch.setattr(sources_store, "read_states", read_states)
    src = KnowledgeSource("o", "n", "chat", "slack", SID)
    uri = slack.thread_address("T0123TEAM", CID, slack.ts_of(AT))
    record: Any = SimpleNamespace(removal_id="r1", rule_id=BOT_THREAD_MARK, source_uri=uri)
    assert asyncio.run(slack_release.excluded_author(src, [record])) == {"r1": verdict}


def test_a_released_hold_keeps_a_mirrored_source_s_bot_thread_while_it_names_no_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a member-access source's row that names no mirror (one judging records
    of its own namespace, as after its name is reused) has its bot-thread records judged
    on its namespace's row, which holds none of its channels: a copy its prefixes keep
    would then be removed on names its own sync never read."""
    from dataclasses import replace

    from server.knowledge.app import slack_release, source_controls
    from server.knowledge.domain.sources import MIRRORED_ACCESS
    from server.knowledge.store import sources as sources_store

    mirror = "acl-" + "b" * 24
    reads: list[tuple[str, dict[str, str]]] = []

    async def controls_of(src: Any) -> Controls:
        return Controls(SID, bot_threads=BotThreads(True, keep_channel_prefixes=("alerts-",)))

    async def fleet(migration: int) -> bool:
        return True

    async def read_states(org: str, ns: str, ids: dict[str, str]) -> dict[str, Any]:
        reads.append((ns, ids))
        detail = json.dumps({"slack_channels": {CID: {"name": "design"}}})
        return {key: {"detail": detail} for key in ids}

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(slack_release, "fleet_at_cached", fleet)
    monkeypatch.setattr(sources_store, "read_states", read_states)
    src = KnowledgeSource("o", "n", "chat", "slack", SID, access=MIRRORED_ACCESS)
    uri = slack.thread_address("T0123TEAM", CID, slack.ts_of(AT))
    record: Any = SimpleNamespace(removal_id="r1", rule_id=BOT_THREAD_MARK, source_uri=uri)
    assert asyncio.run(slack_release.excluded_author(src, [record])) == {"r1": "keep"}
    assert reads == []
    # Named by its mirror, the record is judged on the names of its own state there.
    homed = replace(src, mirror=mirror)
    assert asyncio.run(slack_release.excluded_author(homed, [record])) == {"r1": "remove"}
    assert reads == [(mirror, {SID: SID})]

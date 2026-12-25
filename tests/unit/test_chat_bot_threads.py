"""A chat source's bot thread rule: off by default, it leaves out each thread whose every
message a bot wrote, unless it keeps the thread's channel or one of its authors. Set by a
namespace admin through `knowledge.source.update` once every live replica stores it, shown
to admins, refused on another kind, and read fail-closed like the other controls."""

from __future__ import annotations

import asyncio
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
    return {
        "source_id": SID,
        "retention_days": 0,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 0,
        "optout_reaction": "",
        "secret_policy": "",
        "secret_allow_patterns": [],
        "exclude_authors": ["answer_app"],
        "bot_threads_exclude": 1,
        "bot_threads_keep_channels": [CID],
        "bot_threads_keep_authors": [ALERTS_BOT, ANA],
        "version": 3,
        **over,
    }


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
    assert BotThreads().keeps(OTHER, thread)  # off by default
    assert Controls(SID).bot_threads == BotThreads()
    rule = BotThreads(True, keep_channels=(CID,), keep_authors=(ALERTS_BOT,))
    assert rule.keeps(CID, [_msg(0, "x", "U0OTHER01", bot_id="B0OTHER01")])
    assert rule.keeps(OTHER, thread)
    assert BotThreads(True, keep_authors=(ALERTS,)).keeps(OTHER, thread)  # its member id too
    assert not rule.keeps(OTHER, [_msg(0, "x", "U0OTHER01", bot_id="B0OTHER01")])
    marked = _msg(0, "Refunds take five days.", "U0APP0001", bot_id="B0APP0001")
    marked["metadata"] = {"event_type": ANSWER_APP_EVENT, "event_payload": {}}
    assert BotThreads(True, keep_authors=("answer_app",)).keeps(OTHER, [marked])


# ---- the stored rule -------------------------------------------------------------------


def test_a_stored_rule_reads_back_as_written() -> None:
    """Fails when a controls row the store builds drops or reshapes the rule: a later
    write of any other control would turn it off."""
    from server.knowledge.store import source_controls as store

    rule = BotThreads(True, keep_channels=(CID, "G0123PRIV"), keep_authors=(ALERTS_BOT, ANA))
    src = KnowledgeSource(org="o", namespace="n", name="chat", kind="slack", source_id=SID)
    row = store.controls_row(src, Controls(SID, bot_threads=rule), "", actor="ana", version=4)
    assert (
        row["bot_threads_exclude"],
        row["bot_threads_keep_channels"],
        row["bot_threads_keep_authors"],
    ) == (1, [CID, "G0123PRIV"], [ALERTS_BOT, ANA])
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
        ({}, "gdrive"),  # a kind this build applies no rule to
        ({"bot_threads_exclude": 0}, "gdrive"),
    ],
)
def test_a_rule_this_build_does_not_write_is_unreadable(over: dict[str, Any], kind: str) -> None:
    """Fails when a rule this build would not store reads as the defaults: a reader
    taking it for "off" would copy the threads an admin asked to leave out."""
    with pytest.raises(sc.ControlsUnreadable):
        sc.decode_controls(_row(**over), kind=kind, source_id=SID)


def test_a_row_without_the_columns_is_unreadable() -> None:
    row = _row()
    del row["bot_threads_keep_authors"]
    with pytest.raises(sc.ControlsUnreadable):
        sc.decode_controls(row, kind="slack", source_id=SID)
    off = _row(bot_threads_exclude=0, bot_threads_keep_channels=[], bot_threads_keep_authors=[])
    assert (
        sc.decode_controls(off, kind="gdrive", source_id=SID).controls.bot_threads == BotThreads()
    )


def test_the_gate_names_its_migration_file() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    assert (migrations / f"{sc.BOT_THREADS_MIGRATION}_bot_thread_controls.sql").is_file()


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
    ],
)
def test_a_rule_past_its_bounds_is_refused_before_the_handler(rule: dict[str, Any]) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        KnowledgeSourceBotThreads.model_validate(rule)


def test_the_audit_counts_the_lists_and_names_no_id() -> None:
    assert app._screening_audit(_update(bot_threads=RULE)) == {
        "bot_threads_exclude": True,
        "bot_threads_keep_channel_count": 2,
        "bot_threads_keep_author_count": 1,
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
        ("slack", True, {"exclude": True, "keep_channels": [CID], "keep_authors": [ALERTS_BOT]}),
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
    view = source_controls._view(src, row, [], None, 0, "", admin=admin, check_view=None)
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


def test_threads_left_out_are_kept_under_the_lists_that_decided_them() -> None:
    """Fails when a thread left out under other lists, or one leg 1 no longer lists, is
    still taken as left out: a kept channel or author would never be read."""
    from server.knowledge.app import source_sync_slack as sync

    now = AT + timedelta(days=1)
    rule = BotThreads(True, keep_channels=(CID,))
    recent, old = slack.ts_of(now - timedelta(hours=3)), slack.ts_of(now - timedelta(days=5))
    t: Any = SimpleNamespace(
        now=now,
        bot_threads=rule,
        exclude_authors=("answer_app",),
        bot_left_out={f"{OTHER}/{recent}": "r1", f"{OTHER}/{old}": "r0"},
    )
    state = sync._left_out_state(t)
    assert state["threads"] == {f"{OTHER}/{recent}": "r1"}
    assert sync._left_out_before(state, rule, ("answer_app",)) == state["threads"]
    wider = BotThreads(True, keep_channels=(CID, OTHER))
    assert sync._left_out_before(state, wider, ("answer_app",)) == {}
    assert sync._left_out_before(state, rule, ()) == {}  # another exclude_authors
    assert sync._left_out_before(state, BotThreads(), ("answer_app",)) == {}
    t.bot_threads = BotThreads()
    assert sync._left_out_state(t) == {}


# ---- a removal a hold deferred -----------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "verdict"),
    [
        (BotThreads(True), "remove"),
        (BotThreads(True, keep_channels=(OTHER,)), "remove"),
        (BotThreads(True, keep_channels=(CID,)), "cancel"),  # its channel is kept now
        (BotThreads(), "cancel"),  # the rule is off
    ],
)
def test_a_released_hold_removes_a_bot_thread_while_the_rule_still_leaves_it_out(
    monkeypatch: pytest.MonkeyPatch, rule: BotThreads, verdict: str
) -> None:
    from server.knowledge.app import slack_release, source_controls

    async def controls_of(src: Any) -> Controls:
        return Controls(SID, bot_threads=rule)

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    src: Any = SimpleNamespace(active=True, kind="slack")
    uri = slack.thread_address("T0123TEAM", CID, slack.ts_of(AT))
    record: Any = SimpleNamespace(removal_id="r1", rule_id=BOT_THREAD_MARK, source_uri=uri)
    assert asyncio.run(slack_release.excluded_author(src, [record])) == {"r1": verdict}

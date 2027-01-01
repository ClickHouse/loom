"""A `slack` source's propose item end to end: the turn that lists the workspace's public
channels and offers the ones its patterns match, the confirmation that waits for a person
to add the app, the turn that reads a channel once the app is in it, and the list,
inspect and work-list answers, over the fakes of `test_knowledge_source_sync_slack`.
Nothing here joins a channel: every request a turn sends is a listing or a read of a
channel the app is already in."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from server.auth import reach
from server.core.errors import LoomServerError, OverloadedError
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import slack_sources, source_sync_slack, source_unread
from server.knowledge.app import sources as app
from server.knowledge.app.slack_sources import ADD_THE_APP, READ_AT_NEXT_SYNC, WAITS_FOR_A_PLACE
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import slack_follow
from server.knowledge.domain.sources import SLACK_NAME_RULES_MIGRATION, KnowledgeSource
from server.settings import settings
from tests.unit.slack_fake import refused
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LINK,
    MIGRATIONS,
    _add,
    _added,
    _detail,
    _notice,
    _refusal,
    _stored,
    _turn,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import (
    _chat_mined_by_default as _chat_mined_by_default,  # the fixture
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_follow import (
    ENG_API,
    ENG_OLD,
    ENG_WEB,
    FOLLOW,
    _confirm,
    _entries,
    _past_the_pages,
    _read,
)
from tests.unit.test_knowledge_source_sync_slack import _Docs, _thread, _thread_uri
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG

PROPOSE = {"type": "propose", "include": ["eng-*"], "exclude": ["eng-old"]}
# What a turn may send Slack for a source of the propose item alone.
LISTINGS = {"auth.test", "users.conversations", "conversations.list"}


def _proposing(world: _World, **kw: Any) -> KnowledgeSource:
    """A source of the propose item (and of `links`), #eng-api, #eng-web and #eng-old
    public channels the app is not in, besides the fixture's channels it is in."""
    for cid, name in ((ENG_API, "eng-api"), (ENG_WEB, "eng-web"), (ENG_OLD, "eng-old")):
        world.slack.channel(cid, name, member=False)
    links = kw.pop("links", None)  # a channel item asks the attestation
    kw.setdefault("items", [PROPOSE])
    return _added(world, links=links, members_notified=links is not None, **kw)


def _states(world: _World) -> dict[str, str]:
    """The follow state of each channel the follow or propose item holds."""
    return {cid: e["follow"] for cid, e in _entries(world).items() if e["follow"]}


def _app_added(world: _World, cid: str, name: str) -> None:
    """A person adds the app to the channel `cid`."""
    world.slack.channel(cid, name)


def _asked(world: _World) -> None:
    """A person asks for a turn now, as knowledge.source.sync_now stores it."""
    state = world.store.states["eng-slack"]
    stamp = world.now[0].isoformat(timespec="microseconds")
    state["detail"] = json.dumps(_detail(world) | {"requested_at": stamp, "full": False})


def _inspect(world: _World) -> Any:
    return asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )


def test_the_name_rules_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_slack_name_rules_gate.sql")]
    assert names == [f"{SLACK_NAME_RULES_MIGRATION:03d}_slack_name_rules_gate.sql"]


def test_an_add_or_update_with_a_propose_item_waits_for_every_process_to_know_it(
    world: _World,
) -> None:
    world.fleet.update(ready=False, runs=SLACK_NAME_RULES_MIGRATION - 1)
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_add(_add(links=None, items=[PROPOSE])))
    assert world.fleet["asked"][-1] == SLACK_NAME_RULES_MIGRATION
    world.fleet["ready"] = True
    _added(world)
    world.fleet["ready"] = False
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=[PROPOSE])))
    assert [i["type"] for i in _stored(world).items] == ["channel"]


def test_a_confirmation_on_a_source_with_a_propose_item_waits_for_its_gate(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an offer is confirmed while a process that would clear the
    confirmation still serves."""
    _turn(world, _proposing(world), monkeypatch)
    before = dict(world.store.states)
    world.fleet.update(ready=False, runs=SLACK_NAME_RULES_MIGRATION - 1, asked=[])
    with pytest.raises(OverloadedError):
        _confirm(world, monkeypatch, ENG_API)
    assert world.fleet["asked"] == [SLACK_NAME_RULES_MIGRATION]
    assert world.store.states == before


def test_removing_the_propose_item_opens_no_gate_and_clears_its_state(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _proposing(world, links=[f"https://acme.slack.com/archives/{DESIGN}"])
    _turn(world, src, monkeypatch)
    assert _detail(world)["propose_count"] == 2
    world.fleet.update(ready=False, runs=SLACK_NAME_RULES_MIGRATION - 1, asked=[])
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[{"type": "propose"}])))
    assert [i["type"] for i in _stored(world).items] == ["channel"]
    assert SLACK_NAME_RULES_MIGRATION not in world.fleet["asked"]
    detail = _detail(world)
    assert (detail["propose_read"], detail["propose_count"]) == ("", 0)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world) == {} and "conversations.list" not in world.slack.methods()


@pytest.mark.parametrize(
    ("items", "message"),
    [
        (
            [{"type": "propose", "include": []}],
            "items: a propose item's include names at least one pattern",
        ),
        ([PROPOSE, {"type": "propose", "include": ["ops-*"]}], "one propose item per source"),
    ],
)
def test_a_propose_item_that_cannot_apply_is_refused(
    world: _World, items: list[dict[str, Any]], message: str
) -> None:
    detail = _refusal(app.handle_knowledge_source_add(_add(links=None, items=items)))
    assert detail["code"] == "BAD_CONFIG" and message in detail["message"]
    assert (ORG, NS, "eng-slack") not in world.store.rows


# ---- the turn ---------------------------------------------------------------------------


def test_a_turn_offers_the_public_channels_that_match_and_joins_and_reads_none(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _proposing(world)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok"
    assert world.slack.methods() == ["auth.test", "users.conversations", "conversations.list"]
    listing = world.slack.requests[-1].url.params
    assert (listing["types"], listing["exclude_archived"]) == ("public_channel", "true")
    now = slack_domain.iso_second(world.now[0])
    entries = _entries(world)
    assert _states(world) == {ENG_API: "proposed", ENG_WEB: "proposed"}
    api = entries[ENG_API]
    assert (api["origin"], api["proposed_since"], api["read_from"]) == ("propose", now, "")
    state = result.kind_state
    assert (state["propose_read"], state["propose_listed_at"]) == ("ok", now)
    assert (state["propose_count"], state["propose_skipped_count"]) == (2, 0)
    assert docs.items == [] and "follow_confirmed" not in state


def test_a_confirmed_offer_waits_for_the_app_then_is_read_from_its_confirmation(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _proposing(world)
    _turn(world, src, monkeypatch)
    world.advance(3600)
    out = _confirm(world, monkeypatch, ENG_API)
    at = slack_domain.iso_second(world.now[0])
    digest = sha256_text(_notice())
    assert (out.confirmed, out.proposed_channels) == ([ENG_API], [ENG_API])
    assert _detail(world)["follow_confirmed"] == {ENG_API: {"at": at, "notice_sha256": digest}}
    shown = {c.id: (c.follow, c.confirmed_at) for c in out.channels}
    assert shown == {ENG_API: ("awaiting_member", at), ENG_WEB: ("proposed", "")}
    hint = {c.id: c.hint for c in out.channels}[ENG_API]
    assert hint.startswith(ADD_THE_APP)

    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert set(world.slack.methods()) <= LISTINGS
    assert _states(world) == {ENG_API: "awaiting_member", ENG_WEB: "proposed"}
    assert docs.items == []

    floor = slack_domain.read_floor(at, 30)
    assert floor is not None
    ts = _thread(world, ENG_API, floor + timedelta(seconds=1), [world.now[0]])
    _app_added(world, ENG_API, "eng-api")
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["read_from"], entry["confirmed_at"]) == ("reading", at, at)
    assert entry["origin"] == "propose" and _read(world) == {ENG_API}
    assert docs.written() == [_thread_uri(ENG_API, ts)]
    assert "conversations.join" not in world.slack.methods()


def test_a_confirmation_the_notice_outlived_sends_the_channel_back_to_its_notice(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an offer confirmed for an older notice is read once the app is added:
    its members were told something else."""
    _turn(world, _proposing(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    world.titles[0] = "Platform"  # the notice names the namespace by its new title
    _app_added(world, ENG_API, "eng-api")
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["origin"]) == ("pending_notice", "propose")
    assert _read(world) == set() and docs.items == []
    world.advance(60)
    assert _confirm(world, monkeypatch, ENG_API).proposed_channels == [ENG_API]
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "reading" and _read(world) == {ENG_API}


def test_an_offer_waiting_for_the_app_is_confirmed_again_once_the_notice_changed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmed offer the app is not in keeps waiting for the app after the
    notice changed: no answer lets an admin confirm it again until someone adds the app."""
    _turn(world, _proposing(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "awaiting_member"
    world.titles[0] = "Platform"  # the notice names the namespace by its new title
    shown = {c.id: (c.follow, c.hint) for c in _inspect(world).channels}
    assert shown[ENG_API] == ("pending_notice", "")
    world.advance(60)
    again = _confirm(world, monkeypatch, ENG_API)
    assert again.proposed_channels == [ENG_API]
    assert {c.id: c.follow for c in again.channels}[ENG_API] == "awaiting_member"
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "awaiting_member" and docs.items == []
    _app_added(world, ENG_API, "eng-api")
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "reading" and _read(world) == {ENG_API}


def test_a_notice_changed_while_an_offer_waits_for_the_app_sends_it_back_at_the_next_sync(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    world.titles[0] = "Platform"
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["origin"]) == ("pending_notice", "propose")


def test_the_public_channels_are_listed_hourly_and_when_a_person_asks(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    world.slack.channel("C0000ENG4", "eng-new", member=False)
    world.advance(900)
    result = _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" not in world.slack.methods()
    assert "propose_read" not in result.kind_state and _detail(world)["propose_read"] == "ok"
    assert _states(world) == {ENG_API: "proposed", ENG_WEB: "proposed"}
    _asked(world)
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" in world.slack.methods()
    assert _states(world)["C0000ENG4"] == "proposed"
    # A request that a turn begun later in the same second served asks for no second
    # listing, though a turn that did not end left it stored.
    world.advance(60)
    world.now[0] = world.now[0].replace(microsecond=300_000)
    _asked(world)
    stamp = _detail(world)["requested_at"]
    world.now[0] = world.now[0].replace(microsecond=500_000)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" in world.slack.methods()
    state = world.store.states["eng-slack"]
    state["detail"] = json.dumps(_detail(world) | {"requested_at": stamp})
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" not in world.slack.methods()
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" not in world.slack.methods()
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" in world.slack.methods()


def test_a_failed_public_listing_offers_and_drops_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    listed_at = _detail(world)["propose_listed_at"]
    del world.slack.channels[ENG_WEB]
    world.slack.channel("C0000ENG4", "eng-new", member=False)
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    world.slack.queue("conversations.list", refused("internal_error"))
    result = _turn(world, _stored(world), monkeypatch)
    assert result.status == "ok" and result.kind_state["propose_read"] == "failed"
    assert _states(world) == {ENG_API: "proposed", ENG_WEB: "proposed"}
    assert _detail(world)["propose_listed_at"] == listed_at
    # The next turn does not list again: the try, failed or not, keeps the hour, and the
    # answer still says it failed until the next try.
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" not in world.slack.methods()
    seen = _inspect(world).propose
    assert seen is not None and seen.read == "failed"
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    _turn(world, _stored(world), monkeypatch)
    assert _detail(world)["propose_read"] == "ok"


def test_a_source_of_the_propose_item_alone_notes_no_follow_exclusion(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source with no follow item notes a channel its offers leave out as one
    the follow item's patterns refuse, or names `excluded` uncounted when its listing of
    the app's channels fails: no follow item's patterns judged a channel."""
    src = _proposing(world)
    with source_unread.collecting(src) as col:
        _turn(world, src, monkeypatch)
    noted = [e for entries in col.shared.per_reason.values() for e in entries]
    assert not any(e.rule_id == "follow_exclude" for e in noted) and not col.uncounted
    world.advance(900)
    world.slack.queue("users.conversations", refused("internal_error"))
    with source_unread.collecting(src) as col:
        _turn(world, _stored(world), monkeypatch)
    assert not col.uncounted


def test_a_failed_listing_of_the_app_s_channels_fails_only_a_due_public_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the app's own listing failing on a turn that lists nothing marks the
    last public listing failed, or when one failing on a due turn holds the next listing
    back for the hour."""
    _turn(world, _proposing(world), monkeypatch)
    world.advance(900)
    world.slack.queue("users.conversations", refused("internal_error"))
    result = _turn(world, _stored(world), monkeypatch)
    assert "propose_read" not in result.kind_state and _detail(world)["propose_read"] == "ok"
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    world.slack.queue("users.conversations", refused("internal_error"))
    result = _turn(world, _stored(world), monkeypatch)
    assert result.kind_state["propose_read"] == "failed"
    assert "conversations.list" not in world.slack.methods()
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" in world.slack.methods()
    assert _detail(world)["propose_read"] == "ok"


def test_a_public_listing_past_its_pages_offers_and_drops_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _proposing(world)
    world.slack.page_size = 1
    for n in range(slack_follow.PROPOSE_CHANNEL_PAGES):
        world.slack.channel(f"C000000X{n}", f"other-{n}", member=False)
    result = _turn(world, src, monkeypatch)
    assert result.kind_state["propose_read"] == "failed"
    assert world.slack.methods().count("conversations.list") == slack_follow.PROPOSE_CHANNEL_PAGES
    assert _states(world) == {} and "propose_listed_at" not in result.kind_state
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" not in world.slack.methods()
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    _turn(world, _stored(world), monkeypatch)
    assert "conversations.list" in world.slack.methods()


def test_an_offer_no_longer_matched_leaves_at_once_and_a_read_one_stops(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    _confirm(world, monkeypatch, ENG_API)
    _app_added(world, ENG_API, "eng-api")
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world) == {ENG_API: "reading", ENG_WEB: "proposed"}
    narrowed = PROPOSE | {"exclude": ["eng-old", "eng-web", "eng-api"]}
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[narrowed])))
    # The answers drop the offer before any turn: an exclude pattern settles it.
    assert [(c.id, c.follow) for c in _inspect(world).channels] == [(ENG_API, "reading")]
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world) == {ENG_API: "stopped"} and _read(world) == set()


def test_past_the_follow_limit_the_rest_are_counted_and_not_offered(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 1)
    result = _turn(world, _proposing(world), monkeypatch)
    assert _states(world) == {ENG_API: "proposed"}
    assert result.kind_state["propose_skipped_count"] == 1


def test_the_follow_item_s_channels_take_the_follow_limit_first(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source of both items, the follow item matching a channel the app is in: fails
    when an offer takes the place the followed channel waits in."""
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 2)
    world.slack.channel("C0000OPS1", "ops-api")
    follow = FOLLOW | {"include": ["ops-*"], "exclude": []}
    result = _turn(world, _proposing(world, items=[follow, PROPOSE]), monkeypatch)
    assert _states(world) == {"C0000OPS1": "pending_notice", ENG_API: "proposed"}
    assert result.kind_state["propose_skipped_count"] == 1
    assert result.kind_state["follow_pending_count"] == 1


def test_a_confirmed_offer_waits_while_the_follow_item_holds_every_place(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The follow item grows into the place an offer waits in, then the offer is confirmed
    and the app added: fails when the offer starts its read past the limit, which leaves
    a channel the follow item reads out at the next turn."""
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 2)
    ops_api, ops_web = "C0000OPS1", "C0000OPS2"
    world.slack.channel(ops_api, "ops-api")
    follow = FOLLOW | {"include": ["ops-*"], "exclude": []}
    _turn(world, _proposing(world, items=[follow, PROPOSE]), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ops_api)
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world) == {ops_api: "reading", ENG_API: "proposed"}
    world.slack.channel(ops_web, "ops-web")
    _app_added(world, ENG_API, "eng-api")
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    world.advance(60)
    # The app is in the channel: the step left is the next sync, not adding the app; that
    # sync finds no place, and the step left is a place from then on.
    out = _confirm(world, monkeypatch, ops_web, ENG_API)
    assert {c.id: c.hint for c in out.channels}[ENG_API] == READ_AT_NEXT_SYNC
    for _ in range(2):
        world.advance(60)
        _turn(world, _stored(world), monkeypatch)
        assert _states(world) == {
            ops_api: "reading",
            ops_web: "reading",
            ENG_API: "awaiting_member",
        }
        assert _read(world) == {ops_api, ops_web}
    seen = _inspect(world)
    assert {c.id: c.hint for c in seen.channels}[ENG_API] == WAITS_FOR_A_PLACE
    assert seen.propose is not None
    assert (seen.propose.awaiting, seen.propose.awaiting_place) == (0, 1)
    # The follow item lets a place go: the confirmed offer takes it.
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[follow])))
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world)[ENG_API] == "reading" and ENG_API in _read(world)


def test_a_confirmed_offer_the_app_is_in_is_read_at_the_next_sync_while_places_are_free(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app is already in an offered channel and the follow limit has places free:
    fails when the confirmation's answer, inspect or the counts say it waits for a place
    before any sync found none."""
    src = _proposing(world)
    _app_added(world, ENG_API, "eng-api")
    _turn(world, src, monkeypatch)
    assert _entries(world)[ENG_API]["in_channel"] == "1"
    world.advance(60)
    out = _confirm(world, monkeypatch, ENG_API)
    assert {c.id: c.hint for c in out.channels}[ENG_API] == READ_AT_NEXT_SYNC
    seen = _inspect(world)
    shown = {c.id: (c.follow, c.hint) for c in seen.channels}
    assert shown[ENG_API] == ("awaiting_member", READ_AT_NEXT_SYNC)
    assert seen.propose is not None
    counts = (seen.propose.proposed, seen.propose.awaiting, seen.propose.awaiting_place)
    assert counts == (1, 0, 0)
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world)[ENG_API] == "reading" and _read(world) == {ENG_API}


def test_a_lower_follow_limit_leaves_read_offers_out_before_the_follow_item_s_channels(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The follow item and two offers read every place, then the limit is lowered and
    raised again: fails when the follow item's read channel is left out while the offers
    go on reading, when an offer left out loses its copies, or when it is not read again
    once places are free."""
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 3)
    ops_api = "C0000OPS1"
    world.slack.channel(ops_api, "ops-api")
    follow = FOLLOW | {"include": ["ops-*"], "exclude": []}
    _turn(world, _proposing(world, items=[follow, PROPOSE]), monkeypatch)
    _app_added(world, ENG_API, "eng-api")
    _app_added(world, ENG_WEB, "eng-web")
    world.advance(60)
    _confirm(world, monkeypatch, ops_api, ENG_API, ENG_WEB)
    floor = slack_domain.read_floor(slack_domain.iso_second(world.now[0]), 30)
    assert floor is not None
    ts = _thread(world, ENG_WEB, floor + timedelta(seconds=1), [world.now[0]])
    every = {ops_api, ENG_API, ENG_WEB}
    for limit, read in ((3, every), (2, {ops_api, ENG_API}), (1, {ops_api}), (3, every)):
        monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", limit)
        world.advance(60)
        _turn(world, _stored(world), monkeypatch)
        assert _read(world) == read
        left_out = {cid: "follow_capped" for cid in every - read}
        assert _states(world) == dict.fromkeys(read, "reading") | left_out
        assert docs.retired == []
    assert _thread_uri(ENG_WEB, ts) in docs.written()


def test_a_read_offer_left_out_reads_again_before_a_channel_the_follow_item_waits_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The follow item and two offers read every place, the limit is lowered, a new
    channel matches the follow item and the limit is raised again: fails when the new
    channel takes the freed place while the offer left out waits for one."""
    ops_api, ops_web = "C0000OPS1", "C0000OPS2"
    world.slack.channel(ops_api, "ops-api")
    follow = FOLLOW | {"include": ["ops-*"], "exclude": []}
    _turn(world, _proposing(world, items=[follow, PROPOSE]), monkeypatch)
    _app_added(world, ENG_API, "eng-api")
    _app_added(world, ENG_WEB, "eng-web")
    world.advance(60)
    _confirm(world, monkeypatch, ops_api, ENG_API, ENG_WEB)
    every = {ops_api, ENG_API, ENG_WEB}
    for limit, read in ((3, every), (2, {ops_api, ENG_API})):
        monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", limit)
        world.advance(60)
        _turn(world, _stored(world), monkeypatch)
        assert _read(world) == read
    world.slack.channel(ops_web, "ops-web")
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world)[ops_web] == "follow_capped"
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 3)
    world.advance(60)
    result = _turn(world, _stored(world), monkeypatch)
    assert _states(world) == dict.fromkeys(every, "reading") | {ops_web: "follow_capped"}
    assert _read(world) == every and result.kind_state["follow_skipped"] == ["ops-web"]
    # A place more, and the follow item's new channel takes it.
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 4)
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _states(world)[ops_web] == "pending_notice"


def test_the_lookups_of_read_offers_a_listing_misses_take_turns_past_their_bound(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source of the propose item alone: fails when each turn's lookups start from the
    same channel, as they do when the turn's state write clears the lookup cursor with the
    follow keys: while the listing keeps missing more read offers than FOLLOW_LOOKUPS,
    one past the bound that turned private would never be asked."""
    monkeypatch.setattr(source_sync_slack, "FOLLOW_LOOKUPS", 1)
    src = _proposing(world)
    _app_added(world, ENG_API, "eng-api")
    _app_added(world, ENG_WEB, "eng-web")
    _turn(world, src, monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API, ENG_WEB)
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _read(world) == {ENG_API, ENG_WEB}
    # #eng-api stays readable but moves past the listing's pages; #eng-web turns private.
    _past_the_pages(world)
    world.slack.channels[ENG_API] = world.slack.channels.pop(ENG_API)
    world.slack.channel(ENG_WEB, "eng-web", private=True)
    seen = []
    for _ in range(2):
        world.advance(900)
        _turn(world, _stored(world), monkeypatch)
        seen.append(_entries(world)[ENG_WEB]["status"])
    assert seen == ["ok", "channel_private"]


def test_a_channel_another_item_reads_is_never_offered(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = f"https://acme.slack.com/archives/{DESIGN}"
    offer = {"type": "propose", "include": ["de*", "eng-api"]}
    _turn(world, _proposing(world, links=[link], items=[offer]), monkeypatch)
    assert _states(world) == {ENG_API: "proposed"}


def test_a_channel_an_older_source_offers_is_not_offered_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sources of the propose item in one workspace: fails when the newer one offers a
    channel the older one offers, which the work list would name twice and both could
    read."""
    older = _proposing(world)
    later = asyncio.run(
        app.handle_knowledge_source_add(
            _add(name="eng-slack-2", links=None, items=[PROPOSE], members_notified=False)
        )
    )
    newer = world.store.rows[(ORG, NS, later.name)]

    def offered(name: str) -> dict[str, str]:
        stored = json.loads(world.store.states[name]["detail"]).get("slack_channels") or {}
        return {cid: e["follow"] for cid, e in stored.items()}

    # The newer source's turn runs first and offers both; the older one's offers them too.
    _turn(world, newer, monkeypatch)
    assert offered(newer.name) == {ENG_API: "proposed", ENG_WEB: "proposed"}
    _turn(world, older, monkeypatch)
    assert offered(older.name) == {ENG_API: "proposed", ENG_WEB: "proposed"}
    world.advance(slack_follow.PROPOSE_LIST_EVERY.total_seconds())
    _turn(world, newer, monkeypatch)
    assert offered(newer.name) == {}
    assert json.loads(world.store.states[newer.name]["detail"])["propose_count"] == 0


def test_a_confirmation_naming_a_channel_neither_waiting_nor_offered_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    before = dict(world.store.states)
    with pytest.raises(LoomServerError) as e:
        _confirm(world, monkeypatch, ENG_API, ENG_OLD)
    detail = e.value.to_detail()
    assert detail["reason"] == "not_pending"
    assert [c["id"] for c in detail["channels"]] == [ENG_OLD]
    assert "or proposed" in detail["message"]
    assert world.store.states == before


def test_the_update_audit_row_names_the_proposed_channels_by_id(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    out = _confirm(world, monkeypatch, ENG_API)
    body = _update(confirm_channels=[ENG_API], members_notified=True)
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["confirmed_channels"] == subject["proposed_channels"] == [ENG_API]
    assert "eng-api" not in json.dumps(subject)


def test_a_confirmation_narrowed_to_an_audience_names_the_channels_its_view_shows(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source of a channel item, a follow item and a propose item, a waiting channel,
    an offer and a read channel waiting for the mining notice confirmed in one call
    narrowed to an audience: every confirmation is stored, `confirmed` names in the
    order sent the waiting channel and the read channel, which that view shows,
    `proposed_channels` names none, and the audit row names the channels the answer
    names. The admin who confirms an offer for itself is answered it in both fields."""

    async def read_by(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    # The gate asks whether the audience reads the namespace.
    monkeypatch.setattr(reach, "_namespaces", read_by)
    monkeypatch.setattr(slack_sources, "utc_now", lambda: world.now[0])
    ops_api = "C0000OPS1"
    world.slack.channel(ops_api, "ops-api")
    follow = FOLLOW | {"include": ["ops-*"], "exclude": []}
    # #design is read under a notice that did not name mining, then mining is turned on.
    src = _proposing(world, items=[follow, PROPOSE], links=[LINK], mine_decisions=False)
    _turn(world, src, monkeypatch)
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert _states(world) == {ops_api: "pending_notice", ENG_API: "proposed", ENG_WEB: "proposed"}
    body = _update(confirm_channels=[ops_api, ENG_API, DESIGN], members_notified=True)
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))

    async def narrowed() -> tuple[Any, dict[str, Any]]:
        """The answer and the audit row's subject."""
        with reach.bound(audience):
            out = await app.handle_knowledge_source_update(body)
            return out, app.source_update_audit_subject(body, out.model_dump())

    out, subject = asyncio.run(narrowed())
    at, digest = slack_domain.iso_second(world.now[0]), sha256_text(_notice())
    assert set(_detail(world)["follow_confirmed"]) == {ops_api, ENG_API}
    mined = _detail(world)[slack_domain.MINING_CONFIRMED]
    assert mined == {DESIGN: {"at": at, "notice_sha256": digest}}
    assert (out.confirmed, out.proposed_channels) == ([ops_api, DESIGN], [])
    assert [c.id for c in out.channels] == [DESIGN, ops_api]
    assert subject["confirmed_channels"] == [ops_api, DESIGN] and "proposed_channels" not in subject
    assert (subject["members_notified"], subject["notice_sha256"]) == (True, digest)
    out = _confirm(world, monkeypatch, ENG_WEB)
    assert (out.confirmed, out.proposed_channels) == ([ENG_WEB], [ENG_WEB])


# ---- list, inspect and the work list ----------------------------------------------------


def test_list_counts_the_offers_and_inspect_names_them_to_an_admin(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    _confirm(world, monkeypatch, ENG_API)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    seen = _inspect(world)
    now = slack_domain.iso_second(world.now[0])
    for entry in (listed.sources[0], seen):
        propose = entry.propose
        assert propose is not None
        assert (propose.include, propose.exclude) == (["eng-*"], ["eng-old"])
        assert (propose.read, propose.listed_at) == ("ok", now)
        assert (propose.proposed, propose.awaiting, propose.skipped_count) == (1, 1, 0)
        assert entry.follow is None
    shown = {c.id: (c.follow, c.origin, c.proposed_since) for c in seen.channels}
    assert shown == {
        ENG_API: ("awaiting_member", "propose", now),
        ENG_WEB: ("proposed", "propose", now),
    }
    # A name and a state alone: an offer has no copy to count.
    assert {c.documents for c in seen.channels} == {None}


def _as_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller holds no admin grant on the namespace."""
    from server.knowledge.app import source_items_view

    real = source_items_view.read

    async def as_reader(*args: Any, **kw: Any) -> Any:
        async def no(src: KnowledgeSource) -> bool:
            return False

        return await real(*args, **(kw | {"admin_role": no}))

    monkeypatch.setattr(source_items_view, "read", as_reader)


def test_a_reader_who_is_no_admin_is_shown_no_offer(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _proposing(world), monkeypatch)
    _as_reader(monkeypatch)
    seen = _inspect(world)
    assert seen.channels == []
    assert seen.propose is not None and (seen.propose.proposed, seen.propose.awaiting) == (0, 0)


def test_a_reader_who_is_no_admin_is_shown_no_offer_back_to_its_notice(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an offer that waits for its notice again, after the notice changed
    before the app was added, is shown to a reader below admin as a channel of the
    source."""
    _turn(world, _proposing(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    world.titles[0] = "Platform"
    _app_added(world, ENG_API, "eng-api")
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "pending_notice"
    admin = {c.id: (c.follow, c.origin) for c in _inspect(world).channels}
    assert admin[ENG_API] == ("pending_notice", "propose")
    _as_reader(monkeypatch)
    seen = _inspect(world)
    assert seen.channels == [] and ENG_API not in seen.model_dump_json()


def test_the_admin_work_list_names_each_offer_until_it_is_settled(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import worklist as knowledge_worklist

    monkeypatch.setattr(knowledge_worklist, "sources_store", world.store)

    def listed() -> list[tuple[str, str]]:
        _, _, entries = asyncio.run(knowledge_worklist.channels_proposed(ORG, NS, 10, None))
        return sorted((e.ref, e.state) for e in entries)

    _turn(world, _proposing(world), monkeypatch)
    assert listed() == [(ENG_API, "proposed"), (ENG_WEB, "proposed")]
    _confirm(world, monkeypatch, ENG_API)
    assert listed() == [(ENG_WEB, "proposed")]
    # The channels waiting for their notice are the follow item's alone.
    _, _, waiting = asyncio.run(knowledge_worklist.channels_waiting(ORG, NS, 10, None))
    assert waiting == []

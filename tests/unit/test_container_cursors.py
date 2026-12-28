"""A failing container keeps its position while the others advance: a Slack source's turn
over a fake Slack (`tests.unit.slack_fake`) records each channel's health and synced-through
time, the source's synced-through time is the earliest live channel's, and
`knowledge.source.list` names the channel behind longest (server/knowledge/app/
source_sync_slack.py, server/knowledge/domain/source_containers.py). The tracker's projects
and the code host's repositories are covered beside their turns' other cases
(`test_knowledge_source_sync_linear`, `test_knowledge_source_sync_github`), whose `world`
fixtures clash with this harness's, and the org-wide rows beside theirs
(`test_source_health`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.clients import slack as slack_client
from server.core.datetimes import parse_iso_aware
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
)
from server.knowledge.app import source_sync, source_sync_slack
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import source_containers, sync_health
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.settings import settings
from tests.unit.slack_fake import refused
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    _added,
    _detail,
    _stored,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_follow import ENG_API, FOLLOW, _confirm
from tests.unit.test_knowledge_source_slack_propose import _app_added, _proposing
from tests.unit.test_knowledge_source_sync_slack import (
    BEN,
    DAY,
    _busy,
    _Docs,
    _msg,
    _reply,
    _stored_entry,
    _thread,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG

LINKS = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP, RANDOM)]


def _bound() -> int:
    return content_bound_s(
        settings.knowledge_source_sync_interval_seconds,
        settings.knowledge_source_age_objective_factor,
    )


def _design_fails(monkeypatch: pytest.MonkeyPatch, *failing: str) -> None:
    """Every history read of the design channel (or of each of `failing`) answers 503; the
    others read as before."""
    real = slack_client.history
    down = set(failing or (DESIGN,))

    async def history(token: str, channel: str, **kw: Any) -> Any:
        if channel in down:
            raise slack_client.VendorError("conversations.history: http_503", status=503)
        return await real(token, channel, **kw)

    monkeypatch.setattr(slack_client, "history", history)


def _two_turns(world: _World, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Any]:
    """A turn that reads every channel, then an hour on one whose design channel fails and
    whose random channel was archived meanwhile: the detail before the second, and it."""
    src = _added(world, links=LINKS)
    world.slack.messages[LEADERSHIP] = [_msg(DAY, "budget")]
    assert _turn(world, src, monkeypatch).status == "ok"
    before = _detail(world)
    world.advance(3600)
    world.slack.channel(RANDOM, "random", archived=True)
    _design_fails(monkeypatch)
    return before, _turn(world, src, monkeypatch)


def _at(text: str) -> datetime:
    at = parse_iso_aware(text)
    assert at is not None, text
    return at


def test_a_failing_channel_keeps_its_position_while_the_others_advance(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, result = _two_turns(world, monkeypatch)
    # One channel's failure is its own: the turn ends ok, incomplete, retiring nothing.
    assert result.status == "ok" and not result.complete
    assert source_sync.TurnMark.CONTAINER_FAILED in result.marks
    after = _detail(world)
    was, now = before["slack_channels"], after["slack_channels"]
    assert {k: now[DESIGN][k] for k in ("since", "read_from")} == {
        k: was[DESIGN][k] for k in ("since", "read_from")
    }
    later = slack_domain.ts_key(now[LEADERSHIP]["since"]) > slack_domain.ts_key(
        was[LEADERSHIP]["since"]
    )
    assert later
    held, moved = before["containers"], after["containers"]
    assert (moved[DESIGN]["health"], moved[DESIGN]["error"]) == ("failing", "http_503")
    assert moved[DESIGN]["synced_through"] == held[DESIGN]["synced_through"]
    assert moved[DESIGN]["failures"] == 1 and moved[DESIGN]["name"] == "design"
    assert _at(moved[LEADERSHIP]["synced_through"]) == _at(
        held[LEADERSHIP]["synced_through"]
    ) + timedelta(hours=1)
    assert (moved[RANDOM]["health"], moved[RANDOM]["error"]) == ("stopped", "archived")


def test_an_archived_channel_whose_lookup_fails_is_recorded_failing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an archived channel whose lookup failed is recorded `stopped` from the
    status it held: the turn says a container could not be read while no entry does, and
    the failing channel no longer counts in the source's time."""
    src = _added(world, links=LINKS)
    assert _turn(world, src, monkeypatch).status == "ok"
    world.slack.channel(RANDOM, "random", archived=True)
    world.advance(600)
    _turn(world, src, monkeypatch)
    assert _detail(world)["containers"][RANDOM]["health"] == "stopped"
    # Left out of the app's listing, the archived channel is looked up alone, which fails.
    world.slack.channel(RANDOM, "random", archived=True, member=False)
    real = slack_client.channel_info

    async def channel_info(token: str, channel: str) -> Any:
        if channel == RANDOM:
            raise slack_client.VendorError("conversations.info: http_503", status=503)
        return await real(token, channel)

    monkeypatch.setattr(slack_client, "channel_info", channel_info)
    world.advance(600)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and source_sync.TurnMark.CONTAINER_FAILED in result.marks
    entry = _detail(world)["containers"][RANDOM]
    assert (entry["health"], entry["error"]) == ("failing", "http_503")


def test_a_turn_whose_follow_item_failed_records_its_channel_items(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn whose follow item was not resolved keeps the live entry of a
    channel item that was archived or that the source no longer holds, so the source reads
    behind in a channel it does not read, or drops a followed channel the turn left
    unread."""
    world.slack.channel(ENG_API, "eng-api")
    _added(world, links=LINKS, items=[FOLLOW])
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    world.advance(3600)
    _confirm(world, monkeypatch, ENG_API)
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    assert set(_detail(world)["containers"]) == {DESIGN, LEADERSHIP, RANDOM, ENG_API}
    src = _stored(world)
    kept = [i for i in src.items if i.get("id") != LEADERSHIP]
    world.store.rows[(ORG, NS, src.name)] = dataclasses.replace(src, items=kept)
    world.slack.channel(RANDOM, "random", archived=True)
    # The app's channel listing fails once: the follow item reads no channel this turn.
    world.slack.queue("users.conversations", refused("internal_error"))
    world.advance(900)
    result = _turn(world, _stored(world), monkeypatch)
    assert result.kind_state["follow_read"] == "failed"
    containers = _detail(world)["containers"]
    assert set(containers) == {DESIGN, RANDOM, ENG_API}
    assert (containers[RANDOM]["health"], containers[RANDOM]["error"]) == ("stopped", "archived")
    assert containers[ENG_API]["health"] == "ok"


def test_a_turn_whose_propose_item_failed_keeps_the_channels_it_reads(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn whose propose item was not resolved drops the entry of a channel
    read from an offer: its next turn records it as first seen, so a channel days behind
    reads current again."""
    _turn(world, _proposing(world, links=LINKS), monkeypatch)
    world.advance(3600)
    _confirm(world, monkeypatch, ENG_API)
    _app_added(world, ENG_API, "eng-api")
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    read = _detail(world)["containers"]
    assert read[ENG_API]["health"] == "ok" and read[ENG_API]["synced_through"]
    # The app's channel listing fails once: the propose item reads no offer this turn.
    world.slack.queue("users.conversations", refused("internal_error"))
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    containers = _detail(world)["containers"]
    assert set(containers) == {DESIGN, LEADERSHIP, RANDOM, ENG_API}
    assert containers[ENG_API] == read[ENG_API]


def _asked(
    world: _World, monkeypatch: pytest.MonkeyPatch, **request: Any
) -> tuple[KnowledgeSource, dict[str, Any]]:
    """A source read once, then an hour on a sync request (`request`'s keys added): the
    source and the detail its next turn starts from."""
    src = _added(world, links=LINKS)
    assert _turn(world, src, monkeypatch).status == "ok"
    world.advance(3600)
    asked = _detail(world) | {"requested_at": world.now[0].isoformat(), **request}
    world.store.states["eng-slack"]["detail"] = json.dumps(asked)
    return src, asked


@pytest.mark.parametrize("full", [False, True])
def test_a_failing_channel_holds_no_sync_request(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, full: bool
) -> None:
    """Fails when a sync request, a full one included, stays pending for as long as one
    channel fails: the other channels were read (and walked), so the turn settles it,
    while the failed channel still keeps the turn incomplete. Fails too when that turn,
    which wrote nothing, holds the source's next requested turn as found idle: the failed
    channel was not read."""
    src, asked = _asked(world, monkeypatch, **({"full": True} if full else {}))
    _design_fails(monkeypatch)
    result = _turn(world, src, monkeypatch)
    assert result.settles_request and not result.complete and result.changed == 0
    after = _detail(world)
    assert "requested_at" not in after and "full" not in after
    assert "request_idle_at" not in after
    assert after["containers"][DESIGN]["health"] == "failing"
    assert after["last_complete_at"] == asked["last_complete_at"]


def test_a_turn_whose_every_channel_failed_keeps_the_sync_request(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn that could read none of its channels settles the request it
    served: it read nothing the request asked for."""
    src, asked = _asked(world, monkeypatch)
    _design_fails(monkeypatch, DESIGN, LEADERSHIP, RANDOM)
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed" and not result.settles_request
    after = _detail(world)
    assert after["requested_at"] == asked["requested_at"]
    # The first channel's client error, not a text of the turn's own.
    assert after["error"] == "conversations.history: http_503"
    assert {e["health"] for e in after["containers"].values()} == {"failing"}


def test_a_recovered_channel_keeps_its_time_while_the_walk_owes_newer_days(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel that failed for days, then recovered on a leg cut short, moves
    its synced-through time past the days that leg handed to the walk before the walk
    listed them: they hold messages newer than where the channel stopped."""
    src = _added(world, links=LINKS[:2])
    assert _turn(world, src, monkeypatch).status == "ok"
    held = _detail(world)["containers"][DESIGN]["synced_through"]
    read = slack_client.history
    _design_fails(monkeypatch)
    for _ in range(4):
        world.advance(86400)
        _turn(world, src, monkeypatch)
    # Back, and busy: leg 1 stops at its page bound and hands the days below its own to
    # the walk, which waits.
    monkeypatch.setattr(slack_client, "history", read)
    world.slack.page_size_history = 5
    _busy(world, DESIGN, 40)
    walking = False
    walk = source_sync_slack._walk

    async def waiting(t: Any, cid: str) -> str:
        return await walk(t, cid) if walking else "bound"

    monkeypatch.setattr(source_sync_slack, "_walk", waiting)

    def synced() -> str:
        return str(_detail(world)["containers"][DESIGN]["synced_through"])

    world.advance(600)
    _turn(world, src, monkeypatch)
    assert synced() == held
    # Leg 1 reaches the present while the walk still owes those days.
    world.slack.page_size_history = 999
    world.advance(600)
    _turn(world, src, monkeypatch)
    assert synced() == held
    assert slack_domain.parse_ts(_stored_entry(world)["walk_owed"]) == _at(held)
    # The walk lists them; the next leg that reaches the present moves the time.
    walking = True
    for _ in range(2):
        world.advance(600)
        _turn(world, src, monkeypatch)
    assert _at(synced()) == world.now[0] - timedelta(seconds=60)
    assert _stored_entry(world)["walk_owed"] == ""


def test_a_thread_whose_replies_read_failed_holds_its_channel_s_time(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel's synced-through time moves past a changed thread whose replies
    read answered 503 all turn: its failure is charged only once the turn's end asks Slack,
    after the turn recorded its channels, so its new reply is not in Loom. The other
    channel's time moves on."""
    src = _added(world, links=LINKS[:2])
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    assert _turn(world, src, monkeypatch).status == "ok"
    held = _detail(world)["containers"]
    world.advance(3600)
    _reply(world, DESIGN, ts, _msg(DAY + timedelta(minutes=30), "one more", BEN))

    async def replies(token: str, channel: str, ts: str, **kw: Any) -> Any:
        raise slack_client.VendorError("conversations.replies: http_503", status=503)

    monkeypatch.setattr(slack_client, "replies", replies)
    result = _turn(world, src, monkeypatch)
    assert f"{DESIGN}/{ts}" in result.waited
    moved = _detail(world)["containers"]
    assert moved[DESIGN]["synced_through"] == held[DESIGN]["synced_through"]
    assert _at(moved[LEADERSHIP]["synced_through"]) == _at(
        held[LEADERSHIP]["synced_through"]
    ) + timedelta(hours=1)


def test_the_source_reads_from_its_earliest_live_channel(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_turns(world, monkeypatch)
    detail = _detail(world)
    stuck = _at(detail["containers"][DESIGN]["synced_through"])
    bound = _bound()

    def health(now: datetime) -> sync_health.SourceHealth:
        return sync_health.source_health(
            detail,
            schedule="pull",
            interval_s=settings.knowledge_source_sync_interval_seconds,
            age_factor=settings.knowledge_source_age_objective_factor,
            admin_paused=False,
            budget_paused_until=None,
            now=now,
        )

    # The archived channel, read longer ago, never holds the source back.
    assert health(stuck + timedelta(seconds=60)).state == "current"
    late = stuck + timedelta(seconds=bound + 60)
    assert (health(late).state, health(late).last_synced_at) == ("behind", stuck)
    entries = detail["containers"]
    assert [cid for cid, _ in source_containers.behind(entries, lag_bound_s=bound, now=late)] == [
        DESIGN
    ]
    assert source_containers.lagging(entries, lag_bound_s=bound, now=late) == "design"


def test_the_listing_names_the_channel_behind_longest(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_turns(world, monkeypatch)
    detail = _detail(world)
    stuck = _at(detail["containers"][DESIGN]["synced_through"])

    def listed_at(now: datetime) -> Any:
        monkeypatch.setattr(app, "utc_now", lambda: now)
        out = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
        )
        return out.sources[0].sync

    def inspected_at(now: datetime) -> str:
        monkeypatch.setattr(app, "utc_now", lambda: now)
        body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        return asyncio.run(app.handle_knowledge_source_inspect(body)).sync.lagging_container

    past = stuck + timedelta(seconds=_bound() + 60)
    late = listed_at(past)
    assert late.lagging_container == "design" == inspected_at(past)
    assert [c.id for c in late.containers] == [DESIGN, LEADERSHIP, RANDOM]
    assert late.containers_total == 3
    within = stuck + timedelta(seconds=60)
    assert listed_at(within).lagging_container == "" == inspected_at(within)
    # A mirrored source's sync block is withheld, its containers with it.
    src = world.store.rows[(ORG, NS, "eng-slack")]
    mirrored = dataclasses.replace(src, access=MIRRORED_ACCESS)
    state = world.store.states["eng-slack"]
    shown = app._shown_sync(mirrored, state, detail, past, details=True, excluded=())
    assert (shown.containers, shown.containers_total) == ([], 0)
    assert app.lagging_container(shown.containers_total, detail, _bound(), past) == ""


def test_another_namespace_never_shows_these_containers(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace's listing shows the containers of a source of the same name
    in another namespace of the org."""
    _two_turns(world, monkeypatch)
    src = world.store.rows[(ORG, NS, "eng-slack")]
    world.store.rows[(ORG, "other", src.name)] = dataclasses.replace(
        src, namespace="other", source_id="s-other"
    )
    entry = {"name": "ops", "health": "ok", "synced_through": "", "health_since": ""}
    # The harness's store keeps one state per name: these are kept per namespace.
    states = {
        (NS, src.name): world.store.states[src.name],
        ("other", src.name): {
            "state_value": "",
            "detail": json.dumps({"status": "ok", "containers": {"C0000OPS1": entry}}),
        },
    }

    async def read_states(org: str, ns: str, names: dict[str, str], **_: Any) -> dict[str, Any]:
        assert org == ORG
        return {n: states[(ns, n)] for n in names if (ns, n) in states}

    monkeypatch.setattr(world.store, "read_states", read_states)

    def ids(namespace: str) -> dict[str, list[str]]:
        out = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=namespace))
        )
        return {s.name: [c.id for c in s.sync.containers] for s in out.sources}

    assert ids("other") == {"eng-slack": ["C0000OPS1"]}
    assert ids(NS) == {"eng-slack": [DESIGN, LEADERSHIP, RANDOM]}

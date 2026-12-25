"""A failing container keeps its position while the others advance: a Slack source's turn
over a fake Slack (`tests.unit.slack_fake`) records each channel's health and synced-through
time, the source's synced-through time is the earliest live channel's, and
`knowledge.source.list` names the channel behind longest (server/knowledge/app/
source_sync_slack.py, server/knowledge/domain/source_containers.py). The tracker's projects
are covered beside its turn's other cases (`test_knowledge_source_sync_linear`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.clients import slack as slack_client
from server.core.datetimes import parse_iso_aware
from server.knowledge.api.models_sources import KnowledgeSourceListInput
from server.knowledge.app import source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import source_containers, sync_health
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.settings import settings
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    _added,
    _detail,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import DAY, _Docs, _msg
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG

LINKS = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP, RANDOM)]


def _bound() -> int:
    return content_bound_s(
        settings.knowledge_source_sync_interval_seconds,
        settings.knowledge_source_age_objective_factor,
    )


def _design_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every history read of the design channel answers 503; the others read as before."""
    real = slack_client.history

    async def history(token: str, channel: str, **kw: Any) -> Any:
        if channel == DESIGN:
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
    assert moved[DESIGN]["health"] == "failing" and "http_503" in moved[DESIGN]["error"]
    assert moved[DESIGN]["synced_through"] == held[DESIGN]["synced_through"]
    assert moved[DESIGN]["failures"] == 1 and moved[DESIGN]["name"] == "design"
    assert _at(moved[LEADERSHIP]["synced_through"]) == _at(
        held[LEADERSHIP]["synced_through"]
    ) + timedelta(hours=1)
    assert (moved[RANDOM]["health"], moved[RANDOM]["error"]) == ("stopped", "archived")


def test_a_failing_channel_holds_no_sync_request(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sync request stays pending for as long as one channel fails: the
    other channels were read, so the turn settles it, while the failed channel still
    keeps the turn incomplete."""
    src = _added(world, links=LINKS)
    assert _turn(world, src, monkeypatch).status == "ok"
    world.advance(3600)
    asked = _detail(world) | {"requested_at": world.now[0].isoformat()}
    world.store.states["eng-slack"]["detail"] = json.dumps(asked)
    _design_fails(monkeypatch)
    result = _turn(world, src, monkeypatch)
    assert result.settles_request and not result.complete
    after = _detail(world)
    assert "requested_at" not in after and after["containers"][DESIGN]["health"] == "failing"
    assert after["last_complete_at"] == asked["last_complete_at"]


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

    late = listed_at(stuck + timedelta(seconds=_bound() + 60))
    assert late.lagging_container == "design"
    assert [c.id for c in late.containers] == [DESIGN, LEADERSHIP, RANDOM]
    assert late.containers_total == 3
    assert listed_at(stuck + timedelta(seconds=60)).lagging_container == ""
    # A mirrored source's sync block is withheld, its containers with it.
    src = world.store.rows[(ORG, NS, "eng-slack")]
    mirrored = dataclasses.replace(src, access=MIRRORED_ACCESS)
    state = world.store.states["eng-slack"]
    shown = app._shown_sync(
        mirrored, state, detail, stuck + timedelta(days=1), details=True, excluded=()
    )
    assert (shown.lagging_container, shown.containers, shown.containers_total) == ("", [], 0)


def test_another_namespace_never_shows_these_containers(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_turns(world, monkeypatch)
    src = world.store.rows[(ORG, NS, "eng-slack")]
    other = dataclasses.replace(src, namespace="other", name="ops-slack", source_id="s-ops")
    world.store.rows[(ORG, "other", "ops-slack")] = other
    entry = {"name": "ops", "health": "ok", "synced_through": "", "health_since": ""}
    world.store.states["ops-slack"] = {
        "state_value": "",
        "detail": json.dumps({"status": "ok", "containers": {"C0000OPS1": entry}}),
    }

    def ids(namespace: str) -> dict[str, list[str]]:
        out = asyncio.run(
            app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=namespace))
        )
        return {s.name: [c.id for c in s.sync.containers] for s in out.sources}

    assert ids("other") == {"ops-slack": ["C0000OPS1"]}
    assert ids(NS) == {"eng-slack": [DESIGN, LEADERSHIP, RANDOM]}

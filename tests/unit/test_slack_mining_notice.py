"""Turning a Slack source's decision mining on: each read channel whose members were told
a notice that did not say a model reads it keeps syncing, and none of its documents is
mined, until an admin confirms the notice that says so (`slack.mining_hold`), over the
registry, fake Slack and turn of `test_knowledge_source_slack`."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, get_args

import pytest

from server.core.hashing import sha256_text
from server.knowledge.app import slack_sources, source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import SLACK_MINING_NOTICE_MIGRATION, KnowledgeSource
from server.memory.app import decision_extract
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    LINK,
    MIGRATIONS,
    RANDOM,
    T0,
    _added,
    _detail,
    _notice,
    _ran,
    _record,
    _refusal,
    _stored,
    _turn,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_slack_follow import ENG_API, _following
from tests.unit.test_knowledge_source_sync_slack import _Docs, _thread, _thread_uri
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG

LEADERSHIP_LINK = f"https://acme.slack.com/archives/{LEADERSHIP}"
RANDOM_LINK = f"https://acme.slack.com/archives/{RANDOM}"
PENDING = slack_domain.MINING_PENDING_NOTICE


def _unmined(world: _World) -> KnowledgeSource:
    """#design and #leadership, added under a notice that did not name mining."""
    return _added(world, links=[LINK, LEADERSHIP_LINK], mine_decisions=False)


def _mining_on(world: _World) -> Any:
    return asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))


def _notices(world: _World) -> dict[str, str]:
    """Each stored channel's `mining_notice`, '' for one an older build wrote."""
    stored = _detail(world)["slack_channels"]
    return {cid: str(e.get("mining_notice", "")) for cid, e in stored.items()}


def _statuses(out: Any) -> dict[str, str]:
    return {c.id: c.status for c in out.channels}


def _confirm(world: _World, monkeypatch: pytest.MonkeyPatch, *ids: str) -> Any:
    """`confirm_channels` of `ids`, attested, for the mining notice, at the turn's now."""
    monkeypatch.setattr(slack_sources, "utc_now", lambda: world.now[0])
    body = _update(
        confirm_channels=list(ids),
        members_notified=True,
        expected_notice_sha256=sha256_text(_notice(mining=True)),
    )
    return asyncio.run(app.handle_knowledge_source_update(body))


def _docs_of(*channels: str) -> list[dict[str, str]]:
    """One quiet thread of each of `channels`, unmined, as the mining leg reads it."""
    revision = source_sync.stamp_of(datetime.now(UTC) - timedelta(days=1))
    return [
        {"source_uri": _thread_uri(c, "1765700000.000100"), "source_revision": revision}
        for c in channels
    ]


def _held(src: KnowledgeSource, detail: dict[str, Any], docs: list[dict[str, str]]) -> Any:
    """How many of `docs` the mining leg holds back, by why, and the ones it mines now."""
    held = source_sync._held_of(src, docs, detail)
    ripe = source_sync._ripe_of(src, datetime.now(UTC), held)
    mined = [d["source_uri"] for d in source_sync._unmined(docs, detail, ripe=ripe)]
    why = list(held.values())
    return (why.count("notice"), why.count("no_entry")), mined


def test_the_mining_notice_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_slack_mining_notice_gate.sql")]
    assert names == [f"{SLACK_MINING_NOTICE_MIGRATION:03d}_slack_mining_notice_gate.sql"]


def test_an_add_records_whether_its_notice_named_mining(world: _World) -> None:
    _unmined(world)
    assert _notices(world) == {DESIGN: "not_named", LEADERSHIP: "not_named"}
    world.store.rows.clear()
    world.store.states.clear()
    _added(world, links=[LINK])
    assert _notices(world) == {DESIGN: "named"}


def test_turning_mining_on_holds_each_channel_until_its_mining_notice_is_confirmed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel told a notice without mining is mined once mining is on, stops
    syncing while it waits, or stays held after an admin confirmed the notice that names
    mining in it; or when the confirmation resets its walk."""
    src = _unmined(world)
    _turn(world, src, monkeypatch)
    out = _mining_on(world)
    assert _statuses(out) == {DESIGN: PENDING, LEADERSHIP: PENDING}
    assert (out.notice, out.hint) == (_notice(mining=True), slack_sources.MINING_NOTICE_HINT)
    assert {c.pending_since for c in out.channels} == {slack_domain.iso_second(T0)}
    assert _notices(world) == {DESIGN: "pending", LEADERSHIP: "pending"}
    # The incident's count of channels waiting for their notice reads none of them.
    assert not _detail(world).get("follow_pending_oldest")
    # Both keep syncing.
    world.advance(3600)
    ts = _thread(world, DESIGN, world.now[0] - timedelta(hours=2), [world.now[0]])
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    assert _thread_uri(DESIGN, ts) in docs.written()
    assert _notices(world) == {DESIGN: "pending", LEADERSHIP: "pending"}
    # The mining leg mines neither.
    both = _docs_of(DESIGN, LEADERSHIP)
    assert _held(_stored(world), _detail(world), both) == ((2, 0), [])
    walked = slack_domain.channel_entry(_detail(world)["slack_channels"][DESIGN])
    # #design confirmed: mined from the next leg, before any turn takes the confirmation.
    world.advance(60)
    confirmed = _confirm(world, monkeypatch, DESIGN)
    assert confirmed.confirmed == [DESIGN]
    assert _statuses(confirmed) == {DESIGN: "ok", LEADERSHIP: PENDING}
    assert _held(_stored(world), _detail(world), both) == ((1, 0), [both[0]["source_uri"]])
    _turn(world, _stored(world), monkeypatch)
    assert _notices(world) == {DESIGN: "named", LEADERSHIP: "pending"}
    entry = slack_domain.channel_entry(_detail(world)["slack_channels"][DESIGN])
    assert (entry["read_from"], entry["oldest_seen"]) == (
        walked["read_from"],
        walked["oldest_seen"],
    )
    assert _held(_stored(world), _detail(world), both) == ((1, 0), [both[0]["source_uri"]])


def test_a_channel_confirmed_after_mining_was_on_is_mined_at_once(world: _World) -> None:
    _unmined(world)
    _mining_on(world)
    body = _update(add_links=[RANDOM_LINK], members_notified=True)
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert _statuses(out)[RANDOM] == "ok" and out.hint == ""
    assert _notices(world)[RANDOM] == "named"


def test_turning_mining_off_and_on_again_keeps_each_channel_as_it_was(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unmined(world)
    _mining_on(world)
    _confirm(world, monkeypatch, DESIGN)
    _turn(world, _stored(world), monkeypatch)
    off = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _statuses(off) == {DESIGN: "ok", LEADERSHIP: "ok"} and off.hint == ""
    _turn(world, _stored(world), monkeypatch)
    assert _notices(world) == {DESIGN: "named", LEADERSHIP: "pending"}
    again = _mining_on(world)
    assert _statuses(again) == {DESIGN: "ok", LEADERSHIP: PENDING}
    assert again.hint == slack_sources.MINING_NOTICE_HINT


def test_mining_on_waits_for_every_process_to_hold_unmined_channels(world: _World) -> None:
    """Fails when mining is turned on while an older build runs: its mining leg would mine
    every read channel at once, whatever its notice said."""
    _unmined(world)
    world.fleet.update(ready=False, runs=SLACK_MINING_NOTICE_MIGRATION - 1)
    detail = _refusal(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert (detail["code"], detail["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert _stored(world).mine_decisions is False
    assert _notices(world) == {DESIGN: "not_named", LEADERSHIP: "not_named"}
    world.fleet["runs"] = SLACK_MINING_NOTICE_MIGRATION
    assert _mining_on(world).hint == slack_sources.MINING_NOTICE_HINT
    # Turning it off waits for nothing.
    world.fleet["runs"] = SLACK_MINING_NOTICE_MIGRATION - 1
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _stored(world).mine_decisions is False


def test_an_update_turning_mining_on_is_retried_when_mining_was_turned_off_meanwhile(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update read while the source mined, which the fleet gate therefore let
    through, turns mining on after another admin turned it off meanwhile: an older build's
    mining leg would then mine every read channel."""
    _added(world, links=[LINK])
    world.fleet.update(ready=False, runs=SLACK_MINING_NOTICE_MIGRATION - 1)
    lease = app.sources_lease

    @contextlib.asynccontextmanager
    async def turned_off(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        # Another admin's update turned mining off once this one was read.
        world.store.rows[(ORG, NS, "eng-slack")] = dataclasses.replace(
            _stored(world), mine_decisions=False
        )
        async with lease(org, namespace, **kw):
            yield

    monkeypatch.setattr(app, "sources_lease", turned_off)
    detail = _refusal(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert detail["code"] == "OVERLOADED"
    assert _stored(world).mine_decisions is False
    assert _notices(world) == {DESIGN: "named"}


def test_a_confirmation_is_retried_when_mining_was_turned_on_meanwhile(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmation read while the source did not mine, whose notice therefore
    did not name mining, is stored as a confirmation of the mining notice after another
    admin turned mining on meanwhile: the next turn would name the channel, and the mining
    leg would mine it."""
    _unmined(world)
    lease = app.sources_lease

    @contextlib.asynccontextmanager
    async def turned_on(org: str, namespace: str, **kw: Any) -> AsyncIterator[None]:
        # Another admin's update turned mining on once this confirmation was read.
        world.store.rows[(ORG, NS, "eng-slack")] = dataclasses.replace(
            _stored(world), mine_decisions=True
        )
        async with lease(org, namespace, **kw):
            yield

    monkeypatch.setattr(app, "sources_lease", turned_on)
    body = _update(confirm_channels=[DESIGN], members_notified=True)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert detail["code"] == "OVERLOADED"
    assert slack_domain.MINING_CONFIRMED not in _detail(world)


def test_a_turn_running_while_mining_is_turned_on_leaves_its_channels_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn that read the channels before mining was turned on, and writes
    them back as it read them, lets them be mined."""
    src = _unmined(world)
    read = dict(world.store.states[src.name])
    result = _ran(world, src, monkeypatch)
    _mining_on(world)
    _record(world, src, read, result, monkeypatch)
    assert _notices(world) == {DESIGN: "not_named", LEADERSHIP: "not_named"}
    listed = asyncio.run(
        app.handle_knowledge_source_inspect(
            app.KnowledgeSourceInspectInput(org=src.org, namespace=src.namespace, name=src.name)
        )
    )
    assert _statuses(listed) == {DESIGN: PENDING, LEADERSHIP: PENDING}
    assert _held(_stored(world), _detail(world), _docs_of(DESIGN))[0] == (1, 0)


def test_a_confirmation_without_the_attestation_names_the_channels_waiting_for_mining(
    world: _World,
) -> None:
    _unmined(world)
    _mining_on(world)
    body = _update(confirm_channels=[DESIGN])
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["reason"], detail["notice"]) == ("members_not_notified", _notice(mining=True))
    assert detail["channels"] == [{"id": DESIGN, "name": "design", "status": PENDING}]
    assert slack_domain.MINING_CONFIRMED not in _detail(world)


def test_a_document_of_a_channel_the_source_records_no_entry_for_is_not_mined(
    world: _World,
) -> None:
    src = _added(world, links=[LINK])
    held, mined = _held(src, _detail(world), _docs_of(DESIGN, "C0NOENTRY1"))
    assert (held, mined) == ((0, 1), [_thread_uri(DESIGN, "1765700000.000100")])


def test_a_waiting_channel_that_is_no_longer_read_keeps_its_copies_unmined(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a followed channel waiting for the mining notice is mined once the app
    leaves it: its stopped entry holds no walk and keeps no mark, and a copy that outlives
    the stop, as one a legal hold keeps does, would be mined under a notice that never
    named mining."""
    _turn(world, _following(world, mine_decisions=False), monkeypatch)
    world.advance(3600)
    monkeypatch.setattr(slack_sources, "utc_now", lambda: world.now[0])
    body = _update(confirm_channels=[ENG_API], members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(body))
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _statuses(_mining_on(world))[ENG_API] == PENDING
    world.slack.channel(ENG_API, "eng-api", member=False)
    for _ in range(2):
        world.advance(900)
        _turn(world, _stored(world), monkeypatch)
    assert _detail(world)["slack_channels"][ENG_API]["follow"] == "stopped"
    copy = _docs_of(ENG_API)
    assert _held(_stored(world), _detail(world), copy) == ((1, 0), [])
    meta = {"source_name": "eng-slack"}
    found = slack_sources.copy_mining_hold(ORG, NS, copy[0]["source_uri"], meta)
    assert asyncio.run(found) == "notice"


@pytest.mark.parametrize(("mining", "settled"), [(True, "named"), (False, "not_named")])
def test_an_entry_an_older_build_wrote_reads_as_the_source_mined_and_the_turn_writes_it(
    world: _World, monkeypatch: pytest.MonkeyPatch, mining: bool, settled: str
) -> None:
    """Fails when the upgrade stops a source that mines, or starts mining one that did not:
    an older build's entry holds no `mining_notice`."""
    src = _added(world, links=[LINK], mine_decisions=mining)
    detail = _detail(world)
    detail["slack_channels"][DESIGN].pop("mining_notice")
    world.store.states[src.name]["detail"] = json.dumps(detail)
    if mining:
        assert _held(src, _detail(world), _docs_of(DESIGN))[0] == (0, 0)
    _turn(world, src, monkeypatch)
    assert _notices(world) == {DESIGN: settled}
    assert _stored(world).mine_decisions is mining


def test_a_mining_confirmation_older_than_a_reading_names_nothing() -> None:
    """Fails when a confirmation given for an earlier reading of a channel, whose members may
    since have been told a notice without mining, lets its new reading be mined."""
    entry = slack_domain.channel_entry(
        read_from="2026-12-20T00:00:00+00:00", status="ok", mining_notice="pending"
    )
    old, new = "2026-12-19T00:00:00+00:00", "2026-12-21T00:00:00+00:00"
    settled = slack_domain.settled_mining_notice
    assert settled(entry, source_mines=True, confirmed_at=old)["mining_notice"] == "pending"
    assert settled(entry, source_mines=True, confirmed_at=new)["mining_notice"] == "named"
    assert slack_domain.waits_for_mining_notice(entry, confirmed_at=old)
    assert not slack_domain.waits_for_mining_notice(entry, confirmed_at=new)
    # A channel that holds no walk keeps no mining notice: it is set again when read.
    waiting = slack_domain.channel_entry(follow="pending_notice", mining_notice="named")
    assert "mining_notice" not in slack_domain.stored_entry(waiting)
    assert slack_domain.mining_turned_on({"C1": waiting}) == {"C1": waiting}


def test_decisions_extract_holds_back_the_copies_the_mining_leg_holds_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `loom decisions extract` would mine a copy of a channel the mining leg
    holds back, or hold back one the leg mines: the same hold, read from the source's sync
    state, an untaken confirmation counting at once."""
    _unmined(world)
    _mining_on(world)

    def hold(channel: str, metadata: dict[str, str] | None = None) -> str:
        uri = _thread_uri(channel, "1765700000.000100")
        found = metadata if metadata is not None else {"source_name": "eng-slack"}
        return asyncio.run(slack_sources.copy_mining_hold(ORG, NS, uri, found))

    assert (hold(DESIGN), hold(LEADERSHIP)) == ("notice", "notice")
    _confirm(world, monkeypatch, DESIGN)
    assert (hold(DESIGN), hold(LEADERSHIP)) == ("", "notice")
    # A channel the source records no entry for, and a copy no source of the namespace names.
    assert hold(RANDOM) == "no_entry" and hold(DESIGN, {}) == "no_entry"
    other = slack_sources.copy_mining_hold(ORG, NS, "https://docs.example.com/plan", {})
    assert asyncio.run(other) == ""


def test_decisions_extract_says_how_to_settle_each_hold() -> None:
    reasons = set(get_args(slack_domain.MiningHold)) - {""}
    assert set(decision_extract._NOTICE_HELD) == reasons


class _Gauge:
    def __init__(self) -> None:
        self.values: list[tuple[int, str]] = []

    def set(self, value: int, *, attributes: dict[str, str]) -> None:
        self.values.append((value, attributes["reason"]))


def test_each_sync_pass_sets_the_documents_it_holds_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `loom.knowledge.source.mining_held` adds up what successive passes held
    back, which grows with how often passes run, instead of holding the last pass's count;
    when a pass a dependency held before its extraction leg sets it; or when a process that
    stops running the sync keeps exporting it."""
    from server.knowledge.workers import source_sync as sync_worker
    from server.observability import metrics

    gauge = _Gauge()
    monkeypatch.setattr(metrics, "_mining_held", gauge)
    passes = iter(
        [
            source_sync.PassResult(mining_held_notice=3, mining_held_no_entry=1),
            source_sync.PassResult(mining_held_notice=2),
            source_sync.PassResult(held={"dependency": "embedder", "until": "later"}),
        ]
    )

    async def _sync() -> source_sync.PassResult:
        return next(passes)

    monkeypatch.setattr(sync_worker, "run_sync", _sync)
    for _ in range(3):
        asyncio.run(sync_worker.run_pass())
    assert gauge.values == [(3, "notice"), (1, "no_entry"), (2, "notice"), (0, "no_entry")]
    metrics.clear_mining_held()
    assert gauge.values[-2:] == [(0, "notice"), (0, "no_entry")]

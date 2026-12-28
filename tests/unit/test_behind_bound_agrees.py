"""One factor behind every `behind` bound: a read's coverage and the catalogue card's
content clock move together when `knowledge_source_age_objective_factor` changes, and both
read a source behind at the time of its one lagging channel or project, a mirrored
source's included, whoever reads its card."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from server.core.datetimes import parse_iso_aware
from server.knowledge.app import catalog, catalog_stats, source_sync, sync_health
from server.knowledge.domain.catalog_card import Viewer
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.settings import settings
from tests.unit.catalog_stats_world import NOW, NS, Stores, source
from tests.unit.catalog_stats_world import stores as stores  # the fixture

INTERVAL = 600


async def _both(stores: Stores) -> tuple[tuple[str, int | None], tuple[str, int]]:
    """(state, bound) of the source's coverage, judged as a read's coverage judges it
    (`sync_health.health_rows`, which reads the factor itself), and of the content clock a
    refresh writes."""
    src = source()
    states = {(src.namespace, src.name): {"detail": json.dumps(stores.detail)}}
    coverage = sync_health.health_rows([src], states, {}, NOW)[src.source_id]
    stores.newest = None
    stores.written.clear()
    await catalog_stats.refresh(src)
    content = stores.clocks()["clocks"]["content"]
    return (coverage.state, coverage.lag_bound_s), (content["state"], content["bound_s"])


async def test_factor_moves_card_and_coverage_together(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    stores.detail = {"status": "ok", "last_synced_at": (NOW - timedelta(seconds=1500)).isoformat()}
    assert settings.knowledge_source_age_objective_factor == 3.0
    assert await _both(stores) == (("current", 1800), ("current", 1800))
    monkeypatch.setattr(settings, "knowledge_source_age_objective_factor", 2.0)
    assert await _both(stores) == (("behind", 1200), ("behind", 1200))


def _channel(health: str, synced_through: datetime) -> dict[str, object]:
    at = synced_through.isoformat()
    return {"name": "general", "health": health, "synced_through": at, "health_since": at}


async def test_a_lagging_channel_holds_card_and_coverage_behind_at_its_time(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalogue card's content clock and a read's coverage disagree on a
    source whose last turns completed while one of its channels fell past the bound."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    recent, lagging = NOW - timedelta(seconds=60), NOW - timedelta(seconds=2400)
    stores.detail = {
        "status": "ok",
        "last_synced_at": recent.isoformat(),
        "last_complete_at": recent.isoformat(),
        "containers": {
            "C1": _channel("ok", recent),
            "C2": _channel("failing", lagging),
            "C3": _channel("stopped", NOW - timedelta(days=30)),  # never holds the source
        },
    }
    src = source()
    states = {(src.namespace, src.name): {"detail": json.dumps(stores.detail)}}
    coverage = sync_health.health_rows([src], states, {}, NOW)[src.source_id]
    assert await _both(stores) == (("behind", 1800), ("behind", 1800))
    content = stores.clocks()["clocks"]["content"]
    assert coverage.last_synced_at == parse_iso_aware(content["at"]) == lagging


async def test_a_failing_source_whose_every_channel_stopped_reads_behind_on_its_card(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the content clock of a source with no live channel moves with its failed
    turns: every turn stamps its last sync, so the card reads current while its turns read
    nothing and its coverage reads it not syncing."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    ok_at, failed_at = NOW - timedelta(seconds=2400), NOW - timedelta(seconds=60)
    stores.detail = {
        "status": "failed",
        "last_synced_at": failed_at.isoformat(),
        "last_ok_at": ok_at.isoformat(),
        "last_complete_at": ok_at.isoformat(),
        "containers": {"C1": _channel("stopped", NOW - timedelta(days=30))},
    }
    assert await _both(stores) == (("not_syncing", 1800), ("behind", 1800))
    assert parse_iso_aware(stores.clocks()["clocks"]["content"]["at"]) == ok_at


async def test_a_channel_failing_after_its_recent_leg_reads_alike_on_card_and_coverage(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the catalogue card's content clock reads a source behind while a read's
    coverage reads it current: a channel whose recent leg reaches the present before a
    later leg fails keeps every turn incomplete, so the last complete turn stops, while
    every channel's time moves on."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    # That channel's walk has failed for longer than the bound: no turn completed since.
    stalled = (NOW - timedelta(seconds=2400)).isoformat()
    detail: dict[str, object] = {"last_synced_at": stalled, "last_complete_at": stalled}
    recent = NOW - timedelta(seconds=60)
    turn = source_sync.TurnResult(container_ids=frozenset({"C1", "C2"}))
    turn.container("C1", name="general", health="ok", synced_through=recent.isoformat())
    turn.container("C2", name="random", health="ok", synced_through=recent.isoformat())
    turn.container("C2", name="random", health="failing", error="http_503")
    source_sync._record_turn(detail, turn, NOW.isoformat(), transcribing=False)
    assert (turn.status, detail["last_complete_at"]) == ("ok", stalled)
    stores.detail = detail
    src = source()
    states = {(src.namespace, src.name): {"detail": json.dumps(detail)}}
    coverage = sync_health.health_rows([src], states, {}, NOW)[src.source_id]
    assert await _both(stores) == (("current", 1800), ("current", 1800))
    content = stores.clocks()["clocks"]["content"]
    assert coverage.last_synced_at == parse_iso_aware(content["at"]) == recent


async def test_a_failing_project_holds_a_mirrored_source_s_card_and_coverage_behind(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored source's coverage, or the content clock of its card as a
    reader other than a platform admin sees it, both read from its namespace row, reads
    current while one of its projects fails, though the card's clocks row, read from the
    mirror's row, reads it behind at that project's time."""
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    mirror = "acl-" + "d" * 24
    src = source(
        kind="linear",
        credential_mode="connected",
        access=MIRRORED_ACCESS,
        mirror=mirror,
        items=[{"type": "project", "id": "P1"}, {"type": "project", "id": "P2"}],
    )
    lagging = NOW - timedelta(seconds=2400)
    stored = {"P2": {"name": "P2", "health": "ok", "synced_through": lagging.isoformat()}}
    # The turn a connected tracker source runs when one of its projects fails: it ends ok.
    turn = source_sync.TurnResult(mirror=mirror, container_ids=frozenset({"P1", "P2"}))
    turn.container("P1", name="P1", health="ok", synced_through=NOW.isoformat())
    turn.container("P2", name="P2", health="failing", error="http_503")
    written: dict[str, dict[str, object]] = {}

    async def write_state(org, namespace, key, *, source_id, state_value, detail) -> None:
        written[namespace] = detail

    monkeypatch.setattr(source_sync.store, "write_state", write_state)
    monkeypatch.setattr(source_sync, "_now_iso", NOW.isoformat)
    mirror_row = {"detail": json.dumps({"containers": stored})}
    await source_sync._write_mirrored_state(src, {}, turn, {}, mirror_row)
    assert turn.status == "ok" and set(written) == {NS, mirror}
    states = {(src.namespace, src.name): {"detail": json.dumps(written[NS])}}
    coverage = sync_health.health_rows([src], states, {}, NOW)[src.source_id]
    stores.detail = written[mirror]
    await catalog_stats.refresh(src)
    content = stores.clocks()["clocks"]["content"]
    assert (coverage.state, content["state"]) == ("behind", "behind")
    assert coverage.last_synced_at == parse_iso_aware(content["at"]) == lagging
    for admin in (False, True):
        viewer = Viewer(namespace_admin=admin, platform_admin=False)
        shown = catalog._clocks(src, None, written[NS], viewer, NOW)
        assert shown is not None and shown.content is not None
        assert (shown.content.state, shown.content.at) == ("behind", lagging)

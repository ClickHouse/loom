"""One factor behind every `behind` bound: a read's coverage and the catalogue card's
content clock move together when `knowledge_source_age_objective_factor` changes, and both
read a source behind at the time of its one lagging channel."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from server.core.datetimes import parse_iso_aware
from server.knowledge.app import catalog_stats, sync_health
from server.settings import settings
from tests.unit.catalog_stats_world import NOW, Stores, source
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
    await catalog_stats.refresh(src, now=NOW)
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

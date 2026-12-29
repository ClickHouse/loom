"""Each org's content embedding controls (server/core/embed_controls.py,
docs/architecture/content-shards.md#the-embedding-drain): the stored value they parse from,
the embedding cap a writer reads, the skip of an unusable override, and
/v1/admin/content_embedding.set, which every process adopts with the other overrides."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import boot
from server.core import embed_controls, org_quota, pg, ratelimit, settings_overrides
from server.core import runtime_overrides as ro
from server.core.embed_controls import Controls
from server.insights.app.admin_routes import admin_router
from server.observability import budgets
from server.settings import settings
from tests.unit.test_tenant_inflight_cap import _OverridesTable

NOW = datetime(2026, 3, 1, tzinfo=UTC)
DRIVE = uuid.UUID("11111111-1111-4111-8111-111111111111")
DIRECT = uuid.UUID(int=0)


def test_a_stored_value_sets_only_the_controls_it_names() -> None:
    controls = embed_controls.parsed(
        {"weight": 2, "daily_tokens": 1000, "window_days": 30, "sources": [str(DRIVE)]}
    )
    assert controls == Controls(2.0, 1000, 30, frozenset({DRIVE}))
    assert embed_controls.parsed(controls.as_value()) == controls
    assert embed_controls.parsed({}) == embed_controls.DEFAULT
    assert embed_controls.DEFAULT.as_value() == {}


@pytest.mark.parametrize(
    "value",
    [
        {"weight": 0},
        {"weight": 0.001},
        {"weight": 1001},
        {"weight": "2"},
        {"weight": True},
        {"daily_tokens": 0},
        {"daily_tokens": 1.5},
        {"window_days": -1},
        {"sources": str(DRIVE)},
        {"sources": ["not a uuid"]},
        {"budget": 10},
    ],
)
def test_a_value_that_is_not_usable_refuses(value: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        embed_controls.parsed(value)


def test_the_cap_holds_documents_changed_within_its_window_of_its_sources() -> None:
    capped = Controls(window_days=7, sources=frozenset({DRIVE}))
    assert capped.embeds(NOW - timedelta(days=6), DRIVE, NOW)
    assert not capped.embeds(NOW - timedelta(days=8), DRIVE, NOW)
    # A direct write's source is the zero id, outside a cap that names other sources.
    assert not capped.embeds(NOW, DIRECT, NOW)
    assert Controls(window_days=7).embeds(NOW, DIRECT, NOW)
    assert embed_controls.DEFAULT.embeds(NOW - timedelta(days=10_000), DIRECT, NOW)


def test_an_unusable_override_is_skipped_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(embed_controls, "_controls", {})
    monkeypatch.setattr(embed_controls, "_unusable", set())
    snapshot: ro.Snapshot = {
        ro.CONTENT_EMBEDDING: {("acme",): {"weight": -1}, ("globex",): {"daily_tokens": 5}}
    }
    with caplog.at_level(logging.WARNING, logger="loom.embed_controls"):
        embed_controls.adopt(snapshot)
        embed_controls.adopt(snapshot)
    assert len(caplog.records) == 1
    assert embed_controls.of("acme") == embed_controls.DEFAULT
    assert embed_controls.of("globex").daily_tokens == 5
    assert embed_controls.budgeted() == ["globex"]


def _another_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget what this process holds of the overrides, as one that did not serve the admin
    call."""
    monkeypatch.setattr(ro, "_own", {})
    monkeypatch.setattr(embed_controls, "_controls", {})


def test_an_orgs_controls_reach_every_process_and_a_clear_restores_the_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(pg, "enabled", lambda: False)
    # The other overrides the boot step adopts: put back when the test ends.
    monkeypatch.setattr(settings_overrides, "_adopted", False)
    monkeypatch.setattr(org_quota, "_limits", {})
    monkeypatch.setattr(ratelimit, "_limiter", ratelimit.Limiter())
    monkeypatch.setattr(budgets, "_overrides", budgets.BudgetOverrides())
    table = _OverridesTable()
    monkeypatch.setattr(ro, "_default_client", lambda: table)
    _another_process(monkeypatch)
    app = FastAPI()
    app.include_router(admin_router)
    client = TestClient(app)

    body = {"org": "acme", "weight": 3, "daily_tokens": 50_000, "sources": [str(DRIVE)]}
    r = client.post("/v1/admin/content_embedding.set", json=body)
    assert r.status_code == 200
    stored = {"weight": 3.0, "daily_tokens": 50_000, "sources": [str(DRIVE)]}
    assert r.json() == {"ok": True, "org": "acme", "controls": stored, "previous": {}}
    _another_process(monkeypatch)
    asyncio.run(boot.adopt_runtime_overrides())
    assert embed_controls.of("acme") == Controls(3.0, 50_000, None, frozenset({DRIVE}))
    assert embed_controls.of("globex") == embed_controls.DEFAULT

    r = client.post("/v1/admin/content_embedding.set", json={"org": "acme", "clear": True})
    assert r.status_code == 200 and r.json()["previous"] == stored
    assert r.json()["controls"] == {}
    _another_process(monkeypatch)
    asyncio.run(boot.adopt_runtime_overrides())
    assert embed_controls.of("acme") == embed_controls.DEFAULT
    # A clear takes no control beside it.
    both = {"org": "acme", "clear": True, "weight": 2}
    assert client.post("/v1/admin/content_embedding.set", json=both).status_code == 422


@pytest.mark.parametrize(
    "value",
    [
        {"weight": 0.001},
        {"weight": 1001},
        {"weight": "2"},
        {"daily_tokens": 1.5},
        {"window_days": 36501},
        {"budget": 10},
    ],
)
def test_the_route_refuses_what_a_stored_value_refuses(
    value: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route and a stored override take their controls through one check, so the route
    never stores a value every process would then skip."""
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "cell", "")
    app = FastAPI()
    app.include_router(admin_router)
    r = TestClient(app).post("/v1/admin/content_embedding.set", json={"org": "acme", **value})
    assert r.status_code == 422
    with pytest.raises(ValueError):
        embed_controls.parsed(value)
    # The smallest weight both take.
    assert embed_controls.parsed({"weight": 0.01}).weight == 0.01

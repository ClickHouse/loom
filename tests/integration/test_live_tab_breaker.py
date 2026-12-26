# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An open breaker on the dashboard's Live tab: three `live.query` calls whose upstream
fails open a registration's breaker in this process, and another server process on the
same stores, which ran no leg, lists the source to a namespace admin with its breaker
open, when it opened and its legs' outcomes, read from the broker's audit rows."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from typing import Any

import pytest

from server.live.api.models_sources import LiveSourceListOutput
from tests.integration._live_targets import live_targets  # noqa: F401 — fixture reuse
from tests.integration.test_source_list_org import _WINDOW, served  # noqa: F401 — fixture reuse

# The other process caches its leg states for 15 s, so a read before the audit rows
# landed stands that long.
_LANDED_S = 45.0


@pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user")
async def test_an_open_breaker_shows_on_the_live_tab(
    served: Any,
    live_targets: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from server.core import instances
    from server.core.ch import get_client
    from server.live.app import engines
    from server.settings import settings
    from tests.fixtures.live.engine import Fail, ScriptedEngine
    from tests.integration._live_targets import host, post, token
    from tests.integration._spawn import loom_server
    from tests.integration.test_live_registration_ready import _approved, _registered, _spec

    monkeypatch.setattr(settings, "live_private_hosts", host())
    monkeypatch.setattr(settings, "live_breaker_failures", 3)
    org, admin, _ = await _registered(served, mint_test_token, live_targets, "readonly_one")
    _, approved = await _approved(served, admin, org, _spec(live_targets))
    assert approved.status_code == 200, approved.text[:800]
    # The approved operation's runner fails upstream on every call, after the golden check.
    engine = ScriptedEngine()
    engine.script("c0", Fail())
    adapter = dataclasses.replace(engines.ENGINES["clickhouse"], runner=engine)
    monkeypatch.setitem(engines.ENGINES, "clickhouse", adapter)
    call = {"op": "analytics/events/errors_by_service", "params": _WINDOW}
    answered = []
    for _ in range(4):
        r = await post(served, admin, "live.query", {"org": org, "calls": [call]})
        assert r.status_code == 200, r.text[:800]
        [one] = r.json()["calls"]
        answered.append((one["status"], one["reason"]))
    assert answered == [("unavailable", "upstream_error")] * 3 + [("unavailable", "breaker_open")]

    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_IDENTITY_PROVIDER": "",
        "LOOM_BACKGROUND_WORKERS": "off",
        "LOOM_INSTANCE_LABEL": "it:live-tab-breaker",
    }
    # This process holds the breaker: its heartbeat makes it a live process to the other
    # one, and serving no traffic it counts in no replica's rate-limit share.
    monkeypatch.setattr(settings, "serves_traffic", False)
    viewer = token(mint_test_token, org, "analytics", "viewer")
    try:
        with loom_server("live-tab-breaker", env) as second:
            async with httpx.AsyncClient(base_url=second, timeout=60.0, trust_env=False) as other:
                row = await _open_breaker_listed(other, admin, org, instances, get_client)
                seen = await _list(other, viewer, org)
    finally:
        await instances.beat(get_client(), stopped=True)
    assert row["breaker"] == "open" and row["opened_at"]
    assert row["outcomes_24h"] == {"unavailable:upstream_error": 3, "unavailable:breaker_open": 1}
    assert row["org_cap"] == settings.live_legs_in_flight_per_org
    # Health is a namespace admin's: a viewer's row carries none of it.
    [plain] = seen["sources"]
    assert (plain["breaker"], plain["outcomes_24h"], plain["rate"]) == (None, None, None)


async def _list(client: Any, bearer: str, org: str) -> dict[str, Any]:
    r = await client.post(
        "/v1/live.source.list",
        json={"org": org, "namespace": "analytics"},
        headers={"Authorization": f"Bearer {bearer}"},
    )
    assert r.status_code == 200, r.text[:400]
    page: dict[str, Any] = r.json()
    LiveSourceListOutput.model_validate(page)
    return page


async def _open_breaker_listed(
    client: Any, bearer: str, org: str, instances: Any, get_client: Any
) -> dict[str, Any]:
    """The other process's row once the breaker's and the legs' audit rows, written in
    the background, have landed, beating for this process meanwhile."""
    deadline = time.monotonic() + _LANDED_S
    while True:
        await instances.beat(get_client())
        [row] = (await _list(client, bearer, org))["sources"]
        if row["breaker"] == "open" and sum((row["outcomes_24h"] or {}).values()) == 4:
            return row
        assert time.monotonic() < deadline, row
        await asyncio.sleep(0.5)

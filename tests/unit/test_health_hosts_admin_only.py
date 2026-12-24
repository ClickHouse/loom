"""`/v1/health` and `/v1/health/ready` answer without a token, so the hosts a deployment
calls (a model endpoint off the gateway, a drifted embedding endpoint, the OTLP
collector, the SQL surface's ClickHouse compute) and the host that published its
configuration are named only in a platform admin's answer, read through the real
handler with real tokens. CH-free."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import health
from server.auth.jwt import mint_token
from server.core import deployment_config, pg, readiness
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app import provider_runtime, sql_surface_pg
from server.settings import settings
from server.workers import leader

_OFF_GATEWAY = "embed.example"
_PUBLISHED_URL = "https://published-embed.example/v1"
_COLLECTOR = "https://collector.example:4318"
_ANALYST = "analyst-ch.example"
_PUBLISHER = "cli:publish-host.example"
_HOSTS = (
    _OFF_GATEWAY,
    "published-embed.example",
    "collector.example",
    _ANALYST,
    "publish-host.example",
)


class _Up:
    async def query_one(self, *a: Any, **k: Any) -> Any:
        return {"one": 1}


class _Published:
    """The one `loom.deployment_config` row `deployment_config.check` reads."""

    def __init__(self, stored: dict[str, Any]) -> None:
        self.stored = stored

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return {"value": json.dumps(self.stored), "published_by": _PUBLISHER, "published_at": "t"}


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    import server.core.ch as ch_mod

    monkeypatch.setattr(ch_mod, "get_client", lambda: _Up())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(readiness, "_CHECKS", {})
    readiness.register("config_drift", deployment_config.readiness_check)
    app = FastAPI()
    health.attach(app)
    return app


@pytest.fixture
def exposed(monkeypatch: pytest.MonkeyPatch) -> str:
    """Every host-naming state at once: a saved configuration whose embedding endpoint is
    off the gateway (through the real gateway check), a published embedding endpoint and
    model this process differs from (through the real comparison), an OTLP collector and
    a SQL surface closed on its analyst compute. Returns the drifted model line."""
    gated = provider_runtime.settings.model_copy(deep=True)
    gated.inference_gateway_required = True
    gated.inference_gateway_hosts = "gateway.example"
    gated.openai_base_url = "https://gateway.example/v1"
    gated.anthropic_base_url = "https://gateway.example"
    monkeypatch.setattr(provider_runtime, "settings", gated)
    monkeypatch.setattr(provider_runtime, "_refused", None)
    monkeypatch.setattr(provider_runtime, "_refusal_logged", "")
    setup = ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "openai", "model": "gpt-6-luna"},
            "embedding": {
                "provider": "compatible",
                "model": "text-embedding-3-small",
                "dimensions": 3072,
                "base_url": f"https://{_OFF_GATEWAY}/v1",
            },
            "keys": {"openai": "k"},
        }
    )
    assert provider_runtime._refuse(setup, False, "refused-config")

    monkeypatch.setattr(settings, "deployment", True)
    for key in ("drift", "checked", "published_by", "published_at", "error"):
        monkeypatch.setitem(deployment_config.STATE, key, deployment_config.STATE[key])
    mine = deployment_config.snapshot(settings)
    model = "text-embedding-3-large"
    if mine["embedding_model"] == model:
        model = "text-embedding-3-small"
    published = {**mine, "embedding_base_url": _PUBLISHED_URL, "embedding_model": model}
    asyncio.run(deployment_config.check(_Published(published)))

    monkeypatch.setattr(settings, "otel_exporter_otlp_endpoint", _COLLECTOR)
    monkeypatch.setattr(
        sql_surface_pg,
        "_closed",
        f"Loom could not connect to LOOM_CH_ANALYST_HOST ({_ANALYST}): Connection refused; "
        "run `loom migrate` once it answers",
    )
    return (
        f"LOOM_EMBEDDING_MODEL={mine['embedding_model']!r} differs from the deployment's {model!r}"
    )


def _headers(caller: str) -> dict[str, str]:
    if caller == "anonymous":
        return {}
    token = mint_token(subject="health-reader", org="org", namespaces=["*"], roles=[caller])
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("caller", ["anonymous", "writer", "org_admin", "platform_admin"])
def test_health_names_the_hosts_a_deployment_calls_to_a_platform_admin_alone(
    app: FastAPI, exposed: str, caller: str
) -> None:
    client = TestClient(app)
    body = client.get("/v1/health?include=otel", headers=_headers(caller)).json()
    problems = {p["code"]: p for p in body["problems"]}
    refused = problems["model_configuration_refused"]["message"]
    drifted = problems["config_drift"]["message"]
    block = body["deployment_config"]["drift"]
    surface = problems["sql_surface_unprovisioned"]["message"]
    # Everyone reads which setting is refused or differs, and the values naming no host.
    assert "needs the saved embedding base URL at a host in LOOM_INFERENCE_GATEWAY_HOSTS" in refused
    assert exposed in drifted and exposed in "; ".join(block)
    if caller == "platform_admin":
        assert f"LOOM_INFERENCE_GATEWAY_HOSTS, not {_OFF_GATEWAY}." in refused
        assert repr(_PUBLISHED_URL) in drifted
        assert any(repr(_PUBLISHED_URL) in line for line in block)
        assert body["otel"] == {"mode": "otlp", "endpoint": _COLLECTOR}
        assert _ANALYST in surface
        assert body["deployment_config"]["published_by"] == _PUBLISHER
    else:
        told = json.dumps(body)
        assert [host for host in _HOSTS if host in told] == []
        hostless = "LOOM_EMBEDDING_BASE_URL differs from the deployment's: the shared rows"
        assert hostless in drifted and any(line.startswith(hostless) for line in block)
        assert body["otel"] == {"mode": "otlp"}
        assert surface == "The SQL surface's views admit no row."
        assert "published_by" not in body["deployment_config"]
    # Readiness answers anyone alike: not ready for the drift, naming no host.
    ready = client.get("/v1/health/ready", headers=_headers(caller))
    assert ready.status_code == 503 and ready.json()["failing"] == ["config_drift"]
    reason = ready.json()["checks"]["config_drift"]["reason"]
    assert "LOOM_EMBEDDING_BASE_URL differs from the deployment's:" in reason and exposed in reason
    assert [host for host in _HOSTS if host in json.dumps(ready.json())] == []
    assert body["readiness"]["checks"]["config_drift"]["reason"] == reason


@pytest.mark.usefixtures("exposed")
def test_the_workers_lease_names_the_drift_without_its_hosts() -> None:
    """`?include=workers` shows the lease's reason without a token; the log keeps the
    values (`deployment_config.check`)."""
    aside = leader.stand_aside_reason()
    assert aside.startswith("configuration differs from the deployment's: ")
    assert "LOOM_EMBEDDING_BASE_URL differs from the deployment's:" in aside
    assert _PUBLISHED_URL not in aside
    assert any(repr(_PUBLISHED_URL) in line for line in deployment_config.drift(hosts=True))

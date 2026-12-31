"""A restricted namespace's consent to its org's embedding route end to end, in this process
against the server's ClickHouse: the org's route carries none of the namespace's text until
the namespace's own admin consents for the route's host, which an org admin's org-wide
reach cannot do; the consent is stored and read back by `namespace.get`, and from then on
the namespace's writes go to the org's endpoint. A search's query over the org's standard
namespaces goes to the endpoint too.

The endpoint is the one `test_org_embedding_endpoint` serves: the deterministic embedder's
vectors at the deployment's width, on a loopback address of its own.
"""

from __future__ import annotations

import random

import httpx
import pytest

from server.identity.app import admin_account_routes
from server.settings import settings
from tests.integration._in_process import BASE_URL, application, on_port
from tests.integration._resources import unique_org
from tests.integration.test_org_embedding_endpoint import KEY, Mint, _Endpoint, _post

pytestmark = pytest.mark.asyncio

VAULT = "vault"


async def test_a_restricted_namespace_reaches_the_route_once_its_own_admin_consents(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Mint
) -> None:
    if not settings.embedding_model.startswith("fake-ngram"):
        pytest.skip("the endpoint serves the deterministic embedder's vectors")
    monkeypatch.setattr(settings, "embedding_route_allow_loopback_http", True)
    org = unique_org("embed-opt-in")
    host = f"127.{random.randint(1, 254)}.{random.randint(1, 254)}.{random.randint(1, 254)}"
    endpoint = _Endpoint(settings.embedding_dim)

    async with application(monkeypatch) as app, on_port(endpoint.app, host) as url:
        app.include_router(admin_account_routes.router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await _consent(client, org, f"{url}/v1", endpoint, mint_test_token)


async def _consent(
    client: httpx.AsyncClient, org: str, base_url: str, endpoint: _Endpoint, mint: Mint
) -> None:
    host = httpx.URL(base_url).host
    admin = mint(org=org, roles=["platform_admin"], subject="ops@example.com")
    owner = mint(
        org=org, roles=["org_admin"], subject="alice@example.com", is_service_account=False
    )
    dana = mint(
        org=org,
        namespaces=[VAULT],
        roles=["admin"],
        subject="dana@example.com",
        is_service_account=False,
    )
    # A service account's search reads no private notes beside its namespace.
    writer = mint(org=org, namespaces=["team"], roles=["writer"], subject="sa:writer")
    admission = {"org": org, "action": "admit", "host": host, "private": True}
    admitted = await _post(
        client, "/v1/admin/embedding_endpoint.set", {**admission, "ranges": [f"{host}/32"]}, admin
    )
    assert admitted.status_code == 200, admitted.text
    saved = await _post(
        client,
        "/v1/org.set_embedding_endpoint",
        {"org": org, "base_url": base_url, "api_key": KEY},
        owner,
    )
    assert saved.status_code == 200 and saved.json()["state"] == "verified", saved.text

    registration = {"org": org, "namespace": VAULT, "owner_email": "dana@example.com"}
    made = await _post(client, "/v1/namespace.register", registration, dana)
    assert made.status_code == 200, made.text
    restricted = await _post(
        client, "/v1/namespace.register", {**registration, "classification": "restricted"}, dana
    )
    assert restricted.status_code == 200, restricted.text

    async def write(key: str, value: str) -> None:
        body = {"org": org, "namespace": VAULT, "agent": "a", "memory_key": key, "value": value}
        written = await _post(client, "/v1/memory.set", body, dana)
        assert written.status_code == 200, written.text

    endpoint.asked.clear()
    await write("before", "The vault rotates its keys every ninety days")
    assert not any("ninety days" in text for text in endpoint.inputs())

    consent = {**registration, "embedding_route_host": host}
    refused = await _post(client, "/v1/namespace.register", consent, owner)
    assert refused.status_code in (403, 404), refused.text
    given = await _post(client, "/v1/namespace.register", consent, dana)
    assert given.status_code == 200, given.text
    shown = await _post(client, "/v1/namespace.get", {"org": org, "namespace": VAULT}, dana)
    assert shown.status_code == 200, shown.text
    assert shown.json()["embedding_route_host"] == host

    endpoint.asked.clear()
    await write("after", "The vault keeps its audit trail for seven years")
    assert any("seven years" in text for text in endpoint.inputs())

    # A search's query over the org's standard namespaces goes to the endpoint.
    # A bot write names its labels; [] marks content from outside Loom.
    note = {"org": org, "namespace": "team", "agent": "a", "memory_key": "train", "labels": []}
    noted = await _post(client, "/v1/memory.set", {**note, "value": "Trains leave at nine"}, writer)
    assert noted.status_code == 200, noted.text
    endpoint.asked.clear()
    query = {"org": org, "namespace": "team", "query": "release train schedule"}
    found = await _post(client, "/v1/memory.search", query, writer)
    assert found.status_code == 200, found.text
    assert any("release train schedule" in text for text in endpoint.inputs())

    withdrawn = await _post(
        client, "/v1/namespace.register", {**registration, "embedding_route_host": ""}, dana
    )
    assert withdrawn.status_code == 200, withdrawn.text
    endpoint.asked.clear()
    await write("withdrawn", "The vault's spare keys sit in the second safe")
    assert not any("second safe" in text for text in endpoint.inputs())

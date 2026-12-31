"""An org's embedding route end to end, in this process against the server's stores: a
platform admin admits the org's endpoint host, the org admin sets the route and Loom
verifies it against the deployment's own vectors, the org's writes are embedded by the
endpoint and no other org's are, a held route with no fallback refuses the org's write
with nothing stored, and a save of the route as it was read before a platform admin's
clear is refused.

The endpoint is an OpenAI-compatible `/v1/embeddings` on a loopback address of its own,
which serves the deployment's model: the deterministic embedder's vectors at its width.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from server.embedding.fake import FakeNGramEmbedder, fake_model_name
from server.identity.app import admin_account_routes
from server.settings import settings
from tests.integration._in_process import BASE_URL, application, on_port
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

Mint = Callable[..., str]
KEY = "org-endpoint-key"


class _Endpoint:
    """The org's endpoint: each request's inputs and bearer kept in `asked`."""

    def __init__(self, dim: int) -> None:
        self.model = FakeNGramEmbedder(dim=dim)
        self.asked: list[tuple[str, list[str]]] = []
        self.app = Starlette(routes=[Route("/v1/embeddings", self._embed, methods=["POST"])])

    async def _embed(self, request: Request) -> JSONResponse:
        body = await request.json()
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        self.asked.append((request.headers.get("authorization", ""), texts))
        data = [
            {"object": "embedding", "index": i, "embedding": self.model._embed_raw(t)}
            for i, t in enumerate(texts)
        ]
        usage = {"prompt_tokens": len(texts), "total_tokens": len(texts)}
        return JSONResponse(
            {"object": "list", "data": data, "model": body["model"], "usage": usage}
        )

    def inputs(self) -> list[str]:
        return [text for _, texts in self.asked for text in texts]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _post(client: httpx.AsyncClient, path: str, body: dict[str, Any], token: str) -> Any:
    return await client.post(path, json=body, headers=_bearer(token))


def _to_ms(at: str) -> datetime:
    t = datetime.fromisoformat(at)
    return t.replace(microsecond=t.microsecond // 1000 * 1000)


async def test_a_verified_route_embeds_its_org_s_writes_and_a_held_one_refuses_them(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Mint
) -> None:
    if not settings.embedding_model.startswith("fake-ngram"):
        pytest.skip("the endpoint serves the deterministic embedder's vectors")
    monkeypatch.setattr(settings, "embedding_route_allow_loopback_http", True)
    org, other = unique_org("embed-route"), unique_org("embed-plain")
    # A loopback address no other run's admission holds: admitted ranges never overlap.
    host = f"127.{random.randint(1, 254)}.{random.randint(1, 254)}.{random.randint(1, 254)}"
    endpoint = _Endpoint(settings.embedding_dim)

    async with application(monkeypatch) as app, on_port(endpoint.app, host) as url:
        app.include_router(admin_account_routes.router)  # the platform admin's routes
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            await _route_and_writes(client, (org, other), f"{url}/v1", endpoint, mint_test_token)


async def _route_and_writes(
    client: httpx.AsyncClient,
    orgs: tuple[str, str],
    base_url: str,
    endpoint: _Endpoint,
    mint_test_token: Mint,
) -> None:
    org, other = orgs
    host = httpx.URL(base_url).host
    admin = mint_test_token(
        org=org, roles=["platform_admin"], subject="ops@example.com", is_service_account=False
    )
    owner = mint_test_token(
        org=org, roles=["org_admin"], subject="alice@example.com", is_service_account=False
    )
    person = {"namespaces": ["team"], "roles": ["writer"], "is_service_account": False}
    writer = mint_test_token(org=org, subject="bob@example.com", **person)
    outsider = mint_test_token(org=other, subject="carol@example.com", **person)
    # Before any save, the org admin reads the model its endpoint must answer as.
    first = await _post(client, "/v1/org.embedding_endpoint", {"org": org}, owner)
    assert first.status_code == 200, first.text
    assert (first.json()["state"], first.json()["model"], first.json()["dims"]) == (
        "none",
        fake_model_name(settings.embedding_dim),
        settings.embedding_dim,
    )
    admitted = await _post(
        client,
        "/v1/admin/embedding_endpoint.set",
        {"org": org, "action": "admit", "host": host, "private": True, "ranges": [f"{host}/32"]},
        admin,
    )
    assert admitted.status_code == 200, admitted.text
    assert admitted.json()["admitted_host"] == host

    saved = await _post(
        client,
        "/v1/org.set_embedding_endpoint",
        {"org": org, "base_url": base_url, "api_key": KEY},
        owner,
    )
    assert saved.status_code == 200, saved.text
    route = saved.json()
    assert (route["state"], route["has_key"], route["fallback_to_deployment"]) == (
        "verified",
        True,
        False,
    )
    assert [s["model"] for s in route["spaces"]] == [fake_model_name(settings.embedding_dim)]
    assert KEY not in saved.text
    # The verification sent its canaries with the org's key.
    assert endpoint.asked and {bearer for bearer, _ in endpoint.asked} == {f"Bearer {KEY}"}

    endpoint.asked.clear()
    value = "The release train leaves every second Tuesday"
    body = {"org": org, "namespace": "team", "agent": "a", "memory_key": "train"}
    written = await _post(client, "/v1/memory.set", {**body, "value": value}, writer)
    assert written.status_code == 200, written.text
    assert any(value in text for text in endpoint.inputs())  # the value's embedding text
    read = await _post(client, "/v1/memory.get", body, writer)
    assert read.status_code == 200 and read.json()["value"] == value, read.text

    # A revision by id embeds where its row is stored: on the route, with no fallback.
    endpoint.asked.clear()
    revised = "The release train leaves every second Wednesday"
    by_id = {"org": org, "memory_id": read.json()["memory_id"], "value": revised}
    updated = await _post(client, "/v1/memory.update_by_id", by_id, writer)
    assert updated.status_code == 200, updated.text
    assert any(revised in text for text in endpoint.inputs())

    # A long value's chunks are embedded by the route too, none of them left out.
    endpoint.asked.clear()
    steps = " ".join(f"Step {i} checks build artifact {i} before the train." for i in range(120))
    long = {**body, "memory_key": "checklist", "value": steps}
    chunked = await _post(client, "/v1/memory.set", long, writer)
    assert chunked.status_code == 200, chunked.text
    written_chunks = chunked.json()["chunks_written"]
    assert written_chunks >= 3, chunked.text
    # The value's request, then the chunks': a held chunk would be stored unembedded.
    assert len(endpoint.inputs()) >= 1 + written_chunks

    # Another org's write never reaches the endpoint.
    endpoint.asked.clear()
    theirs = {**body, "org": other, "value": "The other org's own note"}
    assert (await _post(client, "/v1/memory.set", theirs, outsider)).status_code == 200
    assert endpoint.asked == []

    held = await _post(
        client, "/v1/admin/embedding_endpoint.set", {"org": org, "action": "hold"}, admin
    )
    assert held.status_code == 200 and held.json()["state"] == "held", held.text
    refused = await _post(
        client,
        "/v1/memory.set",
        {**body, "memory_key": "held", "value": "Written while the route is held"},
        writer,
    )
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["code"] == "EMBEDDING_ROUTE_HELD"
    assert int(refused.headers["Retry-After"]) >= 1
    missing = await _post(client, "/v1/memory.get", {**body, "memory_key": "held"}, writer)
    assert missing.status_code == 200 and missing.json()["found"] is False, missing.text

    shown = await _post(client, "/v1/org.embedding_endpoint", {"org": org}, owner)
    assert shown.status_code == 200 and shown.json()["state"] == "held", shown.text
    assert KEY not in shown.text

    cleared = await _post(
        client, "/v1/admin/embedding_endpoint.set", {"org": org, "action": "clear"}, admin
    )
    assert cleared.status_code == 200 and cleared.json()["state"] == "none", cleared.text

    # A save of the route as the org admin read it before the clear is refused, with no
    # canary sent and nothing stored; the hold and the clear left who last set it as it was.
    endpoint.asked.clear()
    stale = await _post(
        client,
        "/v1/org.set_embedding_endpoint",
        {"org": org, "base_url": base_url, "expected_generation": route["generation"]},
        owner,
    )
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "embedding_route_changed")
    assert endpoint.asked == []
    after = (await _post(client, "/v1/org.embedding_endpoint", {"org": org}, owner)).json()
    assert (after["state"], after["has_key"], after["base_url"]) == ("none", False, "")
    assert after["generation"] > route["generation"]
    # The save answered the time it wrote, which ClickHouse stores to the millisecond.
    assert route["updated_by"] and after["updated_by"] == route["updated_by"]
    assert _to_ms(after["updated_at"]) == _to_ms(route["updated_at"])

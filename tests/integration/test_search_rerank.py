# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`search.query` reranks its knowledge section's head through an endpoint of the common
shape added live with the settings route, on the test's own ClickHouse through the real
router in this process: the head names the endpoint, a slow endpoint serves the fused
order before the section's deadline and names the skip in coverage and on the ledger,
`loom docs search --rerank` prints the skip in the server's words, a URL is refused, and
the endpoint is sent no passage of a namespace the caller cannot read."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.fixtures.fake_rerank_endpoint import FakeRerankEndpoint
from tests.integration._archived import post, served, token  # noqa: F401 — fixture reuse
from tests.integration._eventually import eventually
from tests.integration._rerank_endpoint import live_endpoint
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

LAMP = "The quillfeather lamp is trimmed at dusk by the keeper on watch."
WICK = "Each quillfeather wick is cut square before the lamp is lit at dusk."
# In the namespace the reader cannot read.
SLUICE = "The quillfeather sluice opens two hours before the spring tide at dusk."
QUERY = "quillfeather lamp wick dusk"
# Where the CLI is told the server is: its requests go to the router in this process.
CLI_BASE = "http://cli.example"


@pytest_asyncio.fixture
async def endpoint(
    served: Any, mint_test_token: Callable[..., str]
) -> AsyncIterator[FakeRerankEndpoint]:
    """The fake as endpoint `fixture`, of the common shape, with a quarter-second timeout."""
    async with live_endpoint(mint_test_token) as fake:
        yield fake


async def _world(served: Any, mint: Callable[..., str]) -> tuple[str, str]:
    """An org whose namespace A holds two documents and B one; the org and A."""
    org = unique_org("rerank")
    a, b = f"ra-{uuid.uuid4().hex[:8]}", f"rb-{uuid.uuid4().hex[:8]}"
    held = {a: {"docs/lamp.md": LAMP, "docs/wick.md": WICK}, b: {"docs/sluice.md": SLUICE}}
    for namespace, documents in held.items():
        writer = token(mint, org, [namespace], "writer")
        for uri, content in documents.items():
            body = {"org": org, "namespace": namespace, "source_uri": uri, "content": content}
            added = await post(served, writer, "knowledge.add", body)
            assert added.status_code == 200, added.text[:300]
    return org, a


async def _search(served: Any, mint: Callable[..., str], org: str, a: str) -> dict[str, Any]:
    reader = token(mint, org, [a], "viewer")
    body = {"org": org, "namespace": a, "query": QUERY, "rerank": "fixture"}
    r = await post(served, reader, "search.query", body)
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


def _rerank_leg(answer: dict[str, Any]) -> dict[str, Any]:
    legs = answer["coverage"]["legs"]
    return dict(next(leg for leg in legs if leg["leg"] == "knowledge")["rerank"])


@pytest.mark.asyncio
async def test_the_knowledge_head_is_reranked_through_the_named_endpoint(
    served: Any, mint_test_token: Callable[..., str], endpoint: FakeRerankEndpoint
) -> None:
    """Fails when the head is not ordered by the endpoint the request named, or when the
    endpoint is sent a passage of a namespace the caller cannot read."""
    org, a = await _world(served, mint_test_token)
    found = await _search(served, mint_test_token, org, a)
    hits = found["knowledge"]["results"]
    assert len(hits) == 2 and {h["ranked_by"] for h in hits} == {"rerank:fixture"}
    assert all(isinstance(h["rerank_score"], float) for h in hits)
    assert _rerank_leg(found) == {"endpoint": "fixture", "state": "applied"}
    sent = [document for body in endpoint.bodies for document in body["documents"]]
    assert sent and not any("sluice" in document for document in sent)


@pytest.mark.asyncio
async def test_a_slow_endpoint_serves_the_fused_order_and_names_the_skip(
    served: Any, mint_test_token: Callable[..., str], endpoint: FakeRerankEndpoint
) -> None:
    """Fails when a search waits for an endpoint past its timeout, serves a reranker's
    label for the fused order, or leaves the skip out of its coverage."""
    endpoint.mode, endpoint.slow_s = "slow", 5.0
    org, a = await _world(served, mint_test_token)
    began = time.monotonic()
    found = await _search(served, mint_test_token, org, a)
    assert time.monotonic() - began < endpoint.slow_s
    hits = found["knowledge"]["results"]
    assert hits and {h["ranked_by"] for h in hits} == {"fusion"}
    assert {h.get("rerank_score") for h in hits} == {None}
    assert _rerank_leg(found) == {
        "endpoint": "fixture",
        "state": "skipped",
        "reason": "timeout",
        "words": "Rerank skipped: timed out.",
    }
    ledger = await eventually(
        lambda: _ledger_rerank(org), max_wait=15.0, description="the search's ledger row"
    )
    assert ledger == {"endpoint": "fixture", "state": "skipped", "reason": "timeout"}


async def _ledger_rerank(org: str) -> dict[str, str] | None:
    """The rerank columns of the org's one `search.query` row on the ledger, once written."""
    from server.core.ch import get_client
    from server.observability.events import get_emitter

    await get_emitter().flush_now()
    rows = await get_client().query_all(
        "SELECT args['out_rerank_endpoint'] AS endpoint, args['out_rerank_state'] AS state,"
        " args['out_rerank_reason'] AS reason FROM loom.agent_events"
        " WHERE org = {org:String} AND operation = 'search.query'",
        params={"org": org},
    )
    return dict(rows[0]) if rows else None


class _Forwarded(httpx.AsyncBaseTransport):
    """The CLI's requests, from the thread it runs in, sent through `client` on the test's
    own event loop, where the stores of this process are connected; keeps each body by its
    path."""

    def __init__(self, client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop) -> None:
        self.client, self.loop = client, loop
        self.bodies: dict[str, list[dict[str, Any]]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        sent = {"Authorization": request.headers.get("Authorization", "")}
        body = await request.aread()
        self.bodies.setdefault(request.url.path, []).append(json.loads(body or b"{}"))

        async def send() -> tuple[int, bytes]:
            r = await self.client.post(request.url.path, content=body, headers=sent)
            return r.status_code, r.content

        status, content = await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(send(), self.loop)
        )
        return httpx.Response(status, content=content, headers={"content-type": "application/json"})


@pytest.mark.asyncio
async def test_the_cli_prints_a_slow_endpoints_skip_in_the_servers_words(
    served: Any,
    mint_test_token: Callable[..., str],
    endpoint: FakeRerankEndpoint,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `loom docs search --rerank` does not send the endpoint's name, or prints
    a slow endpoint's skip in words other than the answer's."""
    from loom import cli

    endpoint.mode, endpoint.slow_s = "slow", 5.0
    org, a = await _world(served, mint_test_token)
    monkeypatch.setenv("LOOM_BASE_URL", CLI_BASE)
    monkeypatch.setenv("LOOM_API_KEY", token(mint_test_token, org, [a], "viewer"))
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    forwarded = _Forwarded(served, asyncio.get_running_loop())
    real_client = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        # The CLI's client alone: one this process's server code builds is left as it is.
        if str(kwargs.get("base_url", "")).startswith(CLI_BASE):
            kwargs["transport"] = forwarded
            kwargs.pop("http2", None)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
    argv = ["docs", "search", QUERY, "--rerank", "fixture", "--org", org, "--namespace", a]
    capsys.readouterr()
    # The command runs its own event loop.
    code = await asyncio.to_thread(cli.main, argv, "loom")
    printed = capsys.readouterr()
    assert code == 0, printed.err[:400]
    assert [b["rerank"] for b in forwarded.bodies["/v1/knowledge.search"]] == ["fixture"]
    assert endpoint.bodies, "the server sent the named endpoint no call"
    assert "Rerank skipped: timed out." in printed.out, printed.out[:800]


@pytest.mark.asyncio
async def test_a_url_is_refused_naming_what_may_be_sent(
    served: Any, mint_test_token: Callable[..., str], endpoint: FakeRerankEndpoint
) -> None:
    org, namespace = unique_org("rerank-url"), "docs"
    reader = token(mint_test_token, org, [namespace], "viewer")
    body = {"org": org, "namespace": namespace, "query": QUERY, "rerank": endpoint.url}
    r = await post(served, reader, "search.query", body)
    assert r.status_code == 422, r.text[:300]
    assert "rerank takes a name, not a URL" in r.text and "fixture" in r.text
    assert endpoint.bodies == []

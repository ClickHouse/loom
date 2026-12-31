"""One `search.query` request with the options it shares with `knowledge.search` serves
the same document refs, in the same order, over HTTP, MCP `loom_search`, `loom call` and
the Python SDK.

A module fixture writes six documents into a fresh org's namespace: four hold the word
`retry`, three of those written in session `s1`. Every surface sends the same request
with a viewer token of that namespace: the literal, newest first, the session filter and
the namespace named. MCP shapes the answer its own way and fills the namespace from the
connection, so the legs compare the knowledge section's refs alone.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from loom import Agent, cli

from tests.integration._eventually import wait_until
from tests.integration._resources import past_rate_limit_sync, unique_org

NAMESPACE, AGENT = "team", "parity"
_MCP_PROTOCOL = "2025-06-18"
# Each document's address, the session it was written in and whether it holds the word.
DOCUMENTS = (
    ("runbooks/retry-budget.md", "s1", True),
    ("runbooks/retry-backoff.md", "s1", True),
    ("runbooks/retry-alerts.md", "s1", True),
    ("runbooks/deploy-window.md", "s1", False),
    ("notes/retry-incident.md", "s2", True),
    ("notes/standup.md", "s2", False),
)
# The documents the request below keeps: those of `s1` that hold the word.
KEPT = {uri for uri, session, holds in DOCUMENTS if session == "s1" and holds}


@dataclass(frozen=True)
class Surfaces:
    base: str
    org: str
    viewer: str = field(repr=False)

    def request(self) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": NAMESPACE,
            "query": "retry budget",
            "contains": "retry",
            "order": "recent",
            "session_ids": ["s1"],
            "namespaces": [NAMESPACE],
        }


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _refs(answer: dict[str, Any]) -> list[str]:
    return [str(hit["ref"]) for hit in (answer.get("knowledge") or {}).get("results") or []]


def _uris(answer: dict[str, Any]) -> set[str]:
    return {str(hit["source_uri"]) for hit in answer["knowledge"]["results"]}


@pytest.fixture(scope="module")
def surfaces(control_plane_url: str) -> Surfaces:
    from server.auth.jwt import mint_token

    org = unique_org("search-surfaces")

    def token(role: str) -> str:
        return mint_token(
            subject=f"surfaces-{role}",
            org=org,
            namespaces=[NAMESPACE],
            roles=[role],
            ttl_seconds=900,
        )

    writer = token("writer")
    for uri, session, holds in DOCUMENTS:
        # Each document says something of its own: a search folds hits of one text into one.
        text = f"{'Retry a failed deploy twice' if holds else 'Deploys run on Tuesdays'}: {uri}."
        body = {
            "org": org,
            "namespace": NAMESPACE,
            "source_uri": uri,
            "title": uri.rsplit("/", 1)[-1],
            "content": f"# {uri}\n\n{text}\n",
            "session_id": session,
        }
        _post(control_plane_url, writer, "knowledge.add", body)
    found = Surfaces(control_plane_url, org, token("viewer"))
    wait_until(
        lambda: _uris(_post(found.base, found.viewer, "search.query", found.request())) == KEPT,
        max_wait=30.0,
        description="the session's documents to be searchable",
    )
    return found


def _mcp(base: str, token: str, method: str, params: dict[str, Any], session: str = "") -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        **({"Mcp-Session-Id": session} if session else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{base}/mcp", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r


def _over_mcp(s: Surfaces) -> dict[str, Any]:
    """The `loom_search` answer to the request, on a session whose client name is the
    agent; the tool reads the connection's namespace, which for this token is the one."""
    hello = {"protocolVersion": _MCP_PROTOCOL, "capabilities": {}, "clientInfo": {"name": AGENT}}
    session = _mcp(s.base, s.viewer, "initialize", hello).headers["Mcp-Session-Id"]
    arguments = {k: v for k, v in s.request().items() if k != "namespace"}
    params = {"name": "loom_search", "arguments": arguments}
    result = _mcp(s.base, s.viewer, "tools/call", params, session).json()["result"]
    assert result["isError"] is False, result
    return dict(result["structuredContent"])


def _over_sdk(s: Surfaces) -> dict[str, Any]:
    async def call() -> dict[str, Any]:
        async with Agent(
            org=s.org, namespace=NAMESPACE, agent=AGENT, api_key=s.viewer, base_url=s.base
        ) as agent:
            return dict(await agent.call("search.query", s.request()))

    return asyncio.run(call())


def _over_cli(s: Surfaces, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    capsys.readouterr()
    code = cli.main(["call", "search.query", "--data", json.dumps(s.request()), "--server", s.base])
    out, err = capsys.readouterr()
    assert code == 0, err
    return dict(json.loads(out))


def test_every_surface_serves_the_same_refs_in_the_same_order(
    surfaces: Surfaces, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a surface drops or rewrites one of the options, so its answer keeps
    another set of documents or lists them in another order than HTTP's."""
    monkeypatch.setenv("LOOM_API_KEY", surfaces.viewer)
    http = _post(surfaces.base, surfaces.viewer, "search.query", surfaces.request())
    assert _uris(http) == KEPT and not http.get("ignored_args"), http.get("ignored_args")
    refs = {
        "http": _refs(http),
        "mcp": _refs(_over_mcp(surfaces)),
        "cli": _refs(_over_cli(surfaces, capsys)),
        "sdk": _refs(_over_sdk(surfaces)),
    }
    assert refs == dict.fromkeys(refs, refs["http"])

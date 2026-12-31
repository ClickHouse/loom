"""`initialize` tells a client what its connection's URL was applied as.

The result's `_meta.loom` carries the toolset the listing resolved to, in its canonical
spelling (an unknown `?toolset=` gets the deployment's), and the connection's
`?reply_chars=` and `?include_per_item=`, each null when the URL sends none or one the
server cannot read. A client compares them with what it asked for rather than trusting
its URL.

Hermetic: the primer render is stubbed; the endpoint runs in-process.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.transport.mcp as mcp
from server.settings import settings


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "mcp_auth_mode", "open")
    monkeypatch.setattr(settings, "mcp_toolset", "core")

    async def instructions(auth: Any, toolset: str | None = None, **_: Any) -> str:
        return ""

    monkeypatch.setattr(mcp, "_initialize_instructions", instructions)
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


def _echo(client: TestClient, query: str) -> dict[str, Any]:
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    r = client.post(f"/mcp{query}", json=rpc)
    assert r.status_code == 200, r.text
    return r.json()["result"]["_meta"]["loom"]


@pytest.mark.parametrize(
    ("query", "toolset"),
    [
        ("?toolset=Context", "context"),
        ("?toolset=core%2Bcontext", "core+context"),
        ("?toolset=context+core+Context", "context+core"),
        ("?toolset=nope", "core"),
        ("", "core"),
    ],
)
def test_the_echo_names_the_toolset_the_listing_resolved_to(
    client: TestClient, query: str, toolset: str
) -> None:
    assert _echo(client, query) == {
        "toolset": toolset,
        "reply_chars": None,
        "include_per_item": None,
    }


def test_the_echo_names_the_deployment_default_for_an_unknown_toolset(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mcp_toolset", "coding")
    assert _echo(client, "?toolset=nope")["toolset"] == "coding"


def test_the_echo_carries_the_connection_reply_ceiling(client: TestClient) -> None:
    assert _echo(client, "?toolset=context&reply_chars=20000") == {
        "toolset": "context",
        "reply_chars": 20000,
        "include_per_item": None,
    }
    # A value the server cannot read binds no ceiling, so none is echoed.
    assert _echo(client, "?toolset=context&reply_chars=many")["reply_chars"] is None


@pytest.mark.parametrize(
    ("query", "echoed"),
    [
        ("?include_per_item=false", False),
        ("?include_per_item=OWN", "own"),
        ("?include_per_item=on", True),
        # A misspelt value reads as none named, and says so.
        ("?include_per_item=fasle", None),
    ],
)
def test_the_echo_carries_the_per_item_value_as_read(
    client: TestClient, query: str, echoed: object
) -> None:
    assert _echo(client, query)["include_per_item"] == echoed

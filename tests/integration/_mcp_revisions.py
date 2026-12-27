"""MCP requests on each served revision, for the integration tests: a stateless 2026-07-28
request, which carries its revision and client in `_meta` and names its method in
standard headers, and a 2025-11-25 request in the session its `initialize` opened."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

MODERN, SESSION = "2026-07-28", "2025-11-25"
ACME = {"name": "Acme Agent", "version": "2.1.0"}


def modern_meta(client: dict[str, str] | None = ACME, run: str = "") -> dict[str, Any]:
    """The `_meta` of a stateless request from `client`, declaring `run` when named."""
    meta: dict[str, Any] = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    if client is not None:
        meta["io.modelcontextprotocol/clientInfo"] = client
    if run:
        meta["loom"] = {"run_id": run}
    return meta


def modern_headers(token: str, method: str, params: dict[str, Any]) -> dict[str, str]:
    """The headers of a stateless request: its revision, its method and, for a call, the
    name it calls."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": MODERN,
        "Mcp-Method": method,
    }
    named = params.get("uri" if method == "resources/read" else "name")
    if method in ("tools/call", "prompts/get", "resources/read") and isinstance(named, str):
        headers["Mcp-Name"] = named
    return headers


async def stateless(
    c: httpx.AsyncClient,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    client: dict[str, str] | None = ACME,
    run: str = "",
    query: str = "",
    **headers: str,
) -> httpx.Response:
    """One stateless request; `headers` are sent over the standard ones."""
    params = params or {}
    sent = {**modern_headers(token, method, params), **headers}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {**params, "_meta": modern_meta(client, run)},
    }
    return await c.post(f"/mcp{query}", json=body, headers=sent)


async def in_session(
    c: httpx.AsyncClient,
    token: str,
    session: str,
    method: str,
    params: dict[str, Any],
    *,
    query: str = "",
) -> httpx.Response:
    """One request in the 2025-11-25 session `session`."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Mcp-Session-Id": session,
        "MCP-Protocol-Version": SESSION,
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await c.post(f"/mcp{query}", json=body, headers=headers)


async def opened(c: httpx.AsyncClient, token: str, name: str, *, query: str = "") -> str:
    """The id of a 2025-11-25 session client `name` opened with `initialize`."""
    session = uuid.uuid4().hex
    params = {"protocolVersion": SESSION, "clientInfo": {"name": name}, "capabilities": {}}
    r = await in_session(c, token, session, "initialize", params, query=query)
    assert r.status_code == 200 and r.json()["result"]["protocolVersion"] == SESSION, r.text
    return session

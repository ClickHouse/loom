"""A token minted for a toolset hands out setups on it: `toolset: "context"` comes back
as the listing names it, every client's setup carries `?toolset=context`, and a client
that connects with the Claude Code setup lists exactly the four read tools. The personal
route takes and echoes a toolset too (auth on only: with auth off it refuses every
caller)."""

from __future__ import annotations

import json
import uuid
from urllib.parse import urlsplit

import httpx
import pytest

from server.auth.jwt import mint_token
from tests.integration._resources import auth_on, past_rate_limit, unique_org
from tests.integration.test_token_mint import _grant_writer, _person_token

pytestmark = pytest.mark.asyncio

CONTEXT_TOOLS = ["loom_search", "loom_fetch", "loom_query", "loom_op"]


async def _mcp(c: httpx.AsyncClient, url: str, token: str, method: str, session: str) -> dict:
    """The result of one JSON-RPC call POSTed to the path and query of a setup's `url`."""
    parts = urlsplit(url)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Mcp-Session-Id": session,
    }
    params = {"protocolVersion": "2025-11-25", "capabilities": {}} if method == "initialize" else {}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = await past_rate_limit(
        lambda: c.post(f"{parts.path}?{parts.query}", json=body, headers=headers)
    )
    assert r.status_code == 200, r.text[:400]
    answer = r.json()
    assert "result" in answer, answer
    return answer["result"]


async def test_a_context_tokens_setup_lists_the_four_read_tools(control_plane_url: str) -> None:
    org = unique_org("toolset")
    person = f"toolset-{uuid.uuid4().hex[:8]}"
    namespace = f"ns-{uuid.uuid4().hex[:8]}"
    await _grant_writer(org, namespace, person, revoke=False)
    headers = {"Authorization": f"Bearer {_person_token(person, namespace, org)}"}
    body = {"namespaces": [namespace], "ttl_days": 1, "toolset": "Context"}
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
            r = await c.post("/v1/me/service_accounts.create", json=body, headers=headers)
            assert r.status_code == 200, r.text
            minted = r.json()
            assert minted["toolset"] == "context"
            assert minted["mcp_url"].endswith("/mcp?toolset=context")
            for client, setup in minted["clients"].items():
                text = json.dumps(setup)
                assert text.count("toolset=") == text.count("/mcp?toolset=context") > 0, client
            url = minted["clients"]["claude-code"]["config"]["mcpServers"]["loom"]["url"]
            assert url == minted["mcp_url"] + "&schema_profile=compact"
            session = uuid.uuid4().hex
            await _mcp(c, url, minted["token"], "initialize", session)
            listed = await _mcp(c, url, minted["token"], "tools/list", session)
            assert [t["name"] for t in listed["tools"]] == CONTEXT_TOOLS
    finally:
        await _grant_writer(org, namespace, person, revoke=True)


async def test_the_personal_route_echoes_the_toolset(control_plane_url: str) -> None:
    if not await auth_on(control_plane_url):
        pytest.skip("with auth off the personal route refuses every caller")
    org = unique_org("toolset-personal")
    person, namespace = (uuid.uuid4().hex for _ in range(2))
    await _grant_writer(org, namespace, person, revoke=False)
    parent = mint_token(
        person,
        org,
        [namespace],
        ["writer"],
        is_service_account=False,
        session_id=f"sign-in-{uuid.uuid4().hex}",
        first_party=True,
        ttl_seconds=3600,
    )
    body = {"namespaces": [namespace], "ttl_days": 1, "toolset": "coding+context"}
    try:
        async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
            r = await c.post(
                "/v1/me/personal_tokens.create",
                json=body,
                headers={"Authorization": f"Bearer {parent}"},
            )
            assert r.status_code == 200, r.text
            minted = r.json()
            assert minted["toolset"] == "coding+context"
            assert minted["mcp_url"].endswith("/mcp?toolset=coding+context")
            command = minted["clients"]["claude-code"]["command"]
            assert command.count("toolset=") == 1 and "?toolset=coding+context" in command
    finally:
        await _grant_writer(org, namespace, person, revoke=True)

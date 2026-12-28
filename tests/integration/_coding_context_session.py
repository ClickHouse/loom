"""The world of a coding-agent session on the `coding+context` listing, run with the
engineer's own agent token as each plugin runs it: the engineer's grants on three
namespaces and two repositories (`reach`), the personal agent token that lists two of the
namespaces (`agent_token`), and the session's MCP and hook clients (`Session`).

Needs a server that checks bearers: with auth off the personal route refuses every
caller, so `reach` skips."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration import _in_process
from tests.integration._eventually import registry_change_adopted
from tests.integration._resources import (
    auth_on_sync,
    grant_row,
    grant_rows,
    past_rate_limit_sync,
    unique_org,
)

TOOLSET = "coding+context"
MCP_PATH = "/mcp?toolset=coding%2Bcontext&schema_profile=plugin"


@dataclass(frozen=True)
class Reach:
    org: str
    person: str
    teammate: str
    listed: tuple[str, str]  # the namespaces the token lists
    unlisted: str  # granted to the engineer, not listed
    joined: str  # a standard repository the engineer joined, not listed
    restricted: str  # a restricted repository the engineer holds a grant on, not listed


@pytest.fixture(scope="module")
def reach(control_plane_url: str) -> Iterator[Reach]:
    """The engineer's grants and the two repositories, written before any request names
    the org, once every server process has read the repository registry again."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("with auth off the personal route refuses every caller")
    from server.code.app.index import repo_registry
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:8]
    r = Reach(
        org=unique_org("plugin-context"),
        person=f"engineer-{tag}",
        teammate=f"teammate-{tag}",
        listed=(f"app-{tag}", f"app-notes-{tag}"),
        unlisted=f"payments-{tag}",
        joined=f"web-{tag}",
        restricted=f"vault-{tag}",
    )
    grants = [
        *(grant_row(r.org, ns, r.person, "writer") for ns in (*r.listed, r.unlisted)),
        *(grant_row(r.org, ns, r.person, "viewer") for ns in (r.joined, r.restricted)),
        grant_row(r.org, r.listed[1], r.teammate, "viewer"),
    ]
    repos = ((r.joined, "standard"), (r.restricted, "restricted"))

    async def register() -> None:
        await grant_rows(get_client(), [{**row, "revoked_at": None} for row in grants])
        for namespace, classification in repos:
            await repo_registry.insert_entry(
                org=r.org,
                namespace=namespace,
                repo=f"acme/{namespace}",
                branch="main",
                classification=classification,
                join_policy="approval",
                github_token="",
                path_prefixes=[],
                exclude=[],
                created_by="plugin-session",
            )
            await CodeRepo().set_state(r.org, namespace, "git_head", "a" * 40)

    async def unregister() -> None:
        for namespace, _ in repos:
            await CodeRepo().deactivate_code_repo(r.org, namespace)

    _in_process.run(register)
    registry_change_adopted(time.monotonic())
    yield r
    _in_process.run(unregister)


def agent_token(c: httpx.Client, r: Reach, mint: Callable[..., str]) -> str:
    """A personal agent token for the engineer, listing two namespaces on `coding+context`,
    minted from a sign-in session that reaches every namespace the engineer holds, so the
    token's own list is all that keeps the third one out."""
    parent = mint(
        org=r.org,
        namespaces=["*"],
        subject=r.person,
        is_service_account=False,
        session_id=f"sign-in-{uuid.uuid4().hex}",
        first_party=True,
        ttl_seconds=3600,
    )
    body = {"namespaces": list(r.listed), "ttl_days": 1, "toolset": TOOLSET}
    got = c.post(
        "/v1/me/personal_tokens.create", json=body, headers={"Authorization": f"Bearer {parent}"}
    )
    assert got.status_code == 200, got.text[:400]
    assert got.json()["toolset"] == TOOLSET
    return str(got.json()["token"])


class Session:
    """One plugin session: MCP calls on the `Mcp-Session-Id` the server assigns at
    `initialize`, sent back as a client does, and hook calls over HTTP. The assigned id
    carries the client's agent, so a call on any web process files under it."""

    def __init__(self, c: httpx.Client, token: str, client: str) -> None:
        self.c, self.token, self.client = c, token, client
        self.mcp_session = ""

    def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json, text/event-stream",
            "X-Loom-Client": self.client,
            "X-Loom-Tool-Loading": "on-demand",
        }
        if self.mcp_session:
            headers["Mcp-Session-Id"] = self.mcp_session
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        r = past_rate_limit_sync(lambda: self.c.post(MCP_PATH, json=body, headers=headers))
        assert r.status_code == 200, r.text[:400]
        self.mcp_session = self.mcp_session or r.headers["mcp-session-id"]
        answer: dict[str, Any] = r.json()
        assert "result" in answer, answer
        return answer

    def search_reply(self, namespaces: list[str]) -> dict[str, Any]:
        """The reply to `loom_search` over `namespaces`, a tool error included: for a
        caller that sends the search again and judges the last reply itself."""
        arguments = {"query": "release checklist", "namespaces": namespaces}
        return self.rpc("tools/call", {"name": "loom_search", "arguments": arguments})

    def search(self, namespaces: list[str]) -> tuple[dict[str, Any], str]:
        """`loom_search` over `namespaces`: its typed answer, and the whole reply's text."""
        answer = self.search_reply(namespaces)
        assert answer["result"].get("isError") is not True, answer
        return answer["result"]["structuredContent"], json.dumps(answer)

    def hook(self, op: str, body: dict[str, Any]) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Loom-Client": self.client,
            "x-loom-call-origin": "hook",
            "x-loom-caller-type": "plugin",
            "x-loom-toolset": TOOLSET,
        }
        return past_rate_limit_sync(lambda: self.c.post(f"/v1/{op}", json=body, headers=headers))

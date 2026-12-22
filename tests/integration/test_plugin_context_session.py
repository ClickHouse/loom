"""A coding-agent session on the `coding+context` listing, run with the engineer's own
agent token, as each plugin runs it: tools over MCP with the plugin's client header and
on-demand schemas, hooks over HTTP with the listing in `x-loom-toolset`.

The engineer holds grants on three namespaces and two repositories; the token lists two
of the namespaces. The session reads the two it lists and the repository the engineer
joined. The third namespace is counted unread and never named, a restricted repository
the token does not name answers as a name nobody registered, and every ledger row of the
session names the listing it came from.

Needs a server that checks bearers: with auth off the personal route refuses every
caller, so the tests skip."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration import _in_process
from tests.integration._eventually import registry_change_adopted, wait_until
from tests.integration._resources import (
    auth_on_sync,
    grant_row,
    grant_rows,
    past_rate_limit_sync,
    unique_org,
)

TOOLSET = "coding+context"
MCP_PATH = "/mcp?toolset=coding%2Bcontext&schema_profile=plugin"
CLIENTS = ("claude-code", "codex")
# One rule per client, unlike each other: a write of content the namespace already holds
# under another key merges into that key and writes nothing at its own.
RULES = {
    "claude-code": "Every change waits for one approval from an owner of the code.",
    "codex": "Release notes name each breaking change and the version that removes it.",
}


@dataclass(frozen=True)
class _Reach:
    org: str
    person: str
    teammate: str
    listed: tuple[str, str]  # the namespaces the token lists
    unlisted: str  # granted to the engineer, not listed
    joined: str  # a standard repository the engineer joined, not listed
    restricted: str  # a restricted repository the engineer holds a grant on, not listed


@pytest.fixture(scope="module")
def reach(control_plane_url: str) -> Iterator[_Reach]:
    """The engineer's grants and the two repositories, written before any request names
    the org, once every server process has read the repository registry again."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("with auth off the personal route refuses every caller")
    from server.code.app.index import repo_registry
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:8]
    r = _Reach(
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


def _agent_token(c: httpx.Client, r: _Reach, mint: Callable[..., str]) -> str:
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


class _Session:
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

    def search(self, namespaces: list[str]) -> tuple[dict[str, Any], str]:
        """`loom_search` over `namespaces`: its typed answer, and the whole reply's text."""
        arguments = {"query": "release checklist", "namespaces": namespaces}
        answer = self.rpc("tools/call", {"name": "loom_search", "arguments": arguments})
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


@pytest.mark.parametrize("client", CLIENTS)
def test_a_plugin_session_reads_its_reach_and_its_ledger_names_the_listing(
    control_plane_url: str,
    reach: _Reach,
    client: str,
    ch_client: Any,
    mint_test_token: Callable[..., str],
) -> None:
    """Fails when the listing holds a context tool twice, when the unlisted namespace is
    read or named, when a hook call is refused, or when a ledger row of the session, its
    handshake's among them, does not name the plugin's agent and the `coding+context`
    listing."""
    r = reach
    with httpx.Client(base_url=control_plane_url, timeout=60) as c:
        token = _agent_token(c, r, mint_test_token)
        s = _Session(c, token, client)
        hello = {"protocolVersion": "2025-11-25", "capabilities": {}}
        s.rpc("initialize", {**hello, "clientInfo": {"name": client, "version": "1"}})
        names = [t["name"] for t in s.rpc("tools/list", {})["result"]["tools"]]
        assert names.count("loom_search") == names.count("loom_op") == 1, names
        assert {"loom_fetch", "loom_query"} <= set(names), names

        listed, _ = s.search(list(r.listed))
        assert listed["namespaces_unread_count"] == 0, listed
        unread, text = s.search([r.unlisted])
        assert unread["namespaces_unread_count"] == 1, unread
        assert r.unlisted not in text

        home, team = r.listed
        packed = s.hook(
            "context.pack", {"org": r.org, "namespace": home, "agent": client, "mode": "startup"}
        )
        assert packed.status_code == 200, packed.text[:400]
        turn = {"thread_id": uuid.uuid4().hex, "role": "user", "content": "Ship the fix."}
        appended = s.hook(
            "conversation.append", {"org": r.org, "namespace": home, "agent": client, **turn}
        )
        assert appended.status_code == 200, appended.text[:400]
        rule = {
            "org": r.org,
            "namespace": team,
            "agent": client,
            "memory_key": f"rules/review-{client}",
            "value": RULES[client],
        }
        saved = s.hook("memory.set", rule)
        assert saved.status_code == 200, saved.text[:400]

        teammate = mint_test_token(
            org=r.org,
            namespaces=[team],
            roles=["viewer"],
            subject=r.teammate,
            is_service_account=False,
        )
        asked = {k: rule[k] for k in ("org", "namespace", "agent", "memory_key")}

        def read_by_teammate() -> dict[str, Any] | None:
            got = c.post(
                "/v1/memory.get", json=asked, headers={"Authorization": f"Bearer {teammate}"}
            )
            assert got.status_code == 200, got.text[:400]
            return got.json() if got.json()["found"] else None

        assert wait_until(read_by_teammate, description="the teammate reads the rule")

    subject = pyjwt.decode(token, options={"verify_signature": False})["sub"]
    called = {"mcp.initialize", "search.query", "context.pack", "conversation.append", "memory.set"}

    def session_rows() -> list[tuple[str, str, str]]:
        # The rows of the token's calls, and the handshake's, which is filed for the
        # connection and found by the agent its client names; empty until every call has one.
        rows = ch_client.query(
            "SELECT operation, agent, args['toolset'] FROM loom.agent_events"
            " WHERE org = {org:String} AND (subject = {subject:String}"
            " OR (operation = 'mcp.initialize' AND agent = {agent:String}))",
            parameters={"org": r.org, "subject": subject, "agent": client},
        ).result_rows
        return rows if called <= {row[0] for row in rows} else []

    rows = wait_until(session_rows, max_wait=30.0, description="the session's ledger rows")
    assert {row[2] for row in rows} == {TOOLSET}, rows
    assert {row[1] for row in rows if row[0] in called} == {client}, rows


def test_a_plugin_token_reads_the_joined_repository_and_not_the_restricted_one(
    control_plane_url: str, reach: _Reach, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the token cannot read the standard repository its engineer joined, or
    when the restricted repository it does not name answers otherwise than a name nobody
    registered, byte for byte once the name is put in place."""
    r = reach
    unknown = f"nowhere-{uuid.uuid4().hex[:8]}"
    with httpx.Client(base_url=control_plane_url, timeout=60) as c:
        s = _Session(c, _agent_token(c, r, mint_test_token), CLIENTS[0])

        def status(namespace: str) -> httpx.Response:
            return s.hook("code.index_status", {"org": r.org, "namespace": namespace})

        joined = status(r.joined)
        if joined.status_code == 412:
            pytest.skip("code plane disabled on this server (LOOM_CODE_INTEL_ENABLED=false)")
        assert joined.status_code == 200, joined.text[:400]
        restricted, missing = status(r.restricted), status(unknown)
    assert restricted.status_code == missing.status_code != 200, missing.text[:400]
    assert restricted.text.replace(r.restricted, unknown) == missing.text

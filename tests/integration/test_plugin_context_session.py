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

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._coding_context_session import TOOLSET, Reach, Session, agent_token
from tests.integration._coding_context_session import reach as reach  # the fixture
from tests.integration._eventually import wait_until

CLIENTS = ("claude-code", "codex")
# One rule per client, unlike each other: a write of content the namespace already holds
# under another key merges into that key and writes nothing at its own.
RULES = {
    "claude-code": "Every change waits for one approval from an owner of the code.",
    "codex": "Release notes name each breaking change and the version that removes it.",
}


@pytest.mark.parametrize("client", CLIENTS)
def test_a_plugin_session_reads_its_reach_and_its_ledger_names_the_listing(
    control_plane_url: str,
    reach: Reach,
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
        token = agent_token(c, r, mint_test_token)
        s = Session(c, token, client)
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
    control_plane_url: str, reach: Reach, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the token cannot read the standard repository its engineer joined, or
    when the restricted repository it does not name answers otherwise than a name nobody
    registered, byte for byte once the name is put in place."""
    r = reach
    unknown = f"nowhere-{uuid.uuid4().hex[:8]}"
    with httpx.Client(base_url=control_plane_url, timeout=60) as c:
        s = Session(c, agent_token(c, r, mint_test_token), CLIENTS[0])

        def status(namespace: str) -> httpx.Response:
            return s.hook("code.index_status", {"org": r.org, "namespace": namespace})

        joined = status(r.joined)
        if joined.status_code == 412:
            pytest.skip("code plane disabled on this server (LOOM_CODE_INTEL_ENABLED=false)")
        assert joined.status_code == 200, joined.text[:400]
        restricted, missing = status(r.restricted), status(unknown)
    assert restricted.status_code == missing.status_code != 200, missing.text[:400]
    assert restricted.text.replace(r.restricted, unknown) == missing.text

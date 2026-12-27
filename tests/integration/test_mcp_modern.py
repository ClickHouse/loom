"""`/mcp` serves the stateless 2026-07-28 revision beside 2025-11-25, against a live server.

Over one keep-alive connection, a client on each revision lists byte-equal tools and reads
the same row. A stateless write is filed under the client its `_meta`
names, and its ledger row names the revision and the client's version; a session write
keeps the client its `initialize` named. A stateless answer carries no session, and a
standard header that differs from the body is refused 400 before anything runs.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._mcp_revisions import MODERN, SESSION, in_session, opened, stateless
from tests.integration._resources import memory_rows, unique_org

pytestmark = pytest.mark.asyncio


def _row(result: dict[str, Any]) -> dict[str, Any]:
    """The row a `memory.get` answer serves, without its timings and read counts."""
    assert result["isError"] is False, result
    answer = result["structuredContent"]
    return {k: answer.get(k) for k in ("found", "memory_id", "value", "version")}


def _ledger(ch_client: Any, org: str, namespace: str) -> Callable[[], Any]:
    def rows() -> list[tuple[str, str, str]] | None:
        found = ch_client.query(
            "SELECT agent, args['mcp_revision'], args['mcp_client_version']"
            " FROM loom.agent_events WHERE org = {org:String} AND namespace = {ns:String}"
            " AND operation = 'memory.set' ORDER BY ts",
            parameters={"org": org, "ns": namespace},
        ).result_rows
        return [tuple(row) for row in found] if len(found) >= 2 else None

    return rows


async def test_both_revisions_list_and_answer_alike(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("mcp-modern"), "desk"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        session = await opened(c, token, "Acme Session")
        legacy = await in_session(c, token, session, "tools/list", {})
        modern = await stateless(c, token, "tools/list", **{"Mcp-Session-Id": session})
        assert modern.status_code == 200, modern.text
        assert "Mcp-Session-Id" not in modern.headers
        assert modern.json()["result"]["resultType"] == "complete"
        assert json.dumps(modern.json()["result"]["tools"]) == json.dumps(
            legacy.json()["result"]["tools"]
        )

        write = {"namespace": ns, "memory_key": "deploy/window", "value": "Tuesdays"}
        call = {"name": "loom_memory_set", "arguments": write}
        written = await stateless(c, token, "tools/call", call)
        assert written.status_code == 200 and not written.json()["result"]["isError"]
        again = {**write, "memory_key": "deploy/freeze", "value": "Fridays"}
        kept = await in_session(
            c, token, session, "tools/call", {"name": "loom_memory_set", "arguments": again}
        )
        assert not kept.json()["result"]["isError"], kept.text

        key = {"namespace": ns, "agent": "acme-agent", "memory_key": "deploy/window"}
        read = {"name": "loom_memory_get", "arguments": key}
        by_modern = (await stateless(c, token, "tools/call", read)).json()["result"]
        by_session = (await in_session(c, token, session, "tools/call", read)).json()["result"]
        assert _row(by_modern) == _row(by_session)
        assert _row(by_modern)["value"] == "Tuesdays"

    rows = wait_until(_ledger(ch_client, org, ns), max_wait=30, description="both writes' rows")
    assert rows == [("acme-agent", MODERN, "2.1.0"), ("acme-session", SESSION, "")]


async def test_a_header_that_differs_from_the_body_is_refused_before_anything_runs(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("mcp-modern-hdr"), "desk"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer")
    write = {"namespace": ns, "memory_key": "k", "value": "v"}
    call = {"name": "loom_memory_set", "arguments": write}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        refused = await stateless(c, token, "tools/call", call, **{"Mcp-Name": "loom_memory_get"})
        assert refused.status_code == 400
        assert refused.json()["error"]["code"] == -32020
        removed = await stateless(c, token, "ping")
        assert removed.status_code == 404 and removed.json()["error"]["code"] == -32601
    assert memory_rows(ch_client, org) == []

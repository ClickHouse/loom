"""`agent.tools(toolset=...)` against a running server: the model reads what an MCP client
of the same connection reads.

The helper's definitions are the connection's `tools/list` in order, and its hash is the
server's `listing_hash`. A call's text is the raw `tools/call` text at the same
`reply_chars`, a long document read through `loom_fetch` and its `next` calls joins to the
stored text, a write routed through `loom_op` on `context` is refused with the toolset
that serves it and changes nothing while a viewer's read is served, a search over 200
namespaces fans out past its limit and lists no vector entry at the default coverage
view, the ledger rows of the calls name the Agent, its namespace, its run, the scope and
the turn, and the connection's `reply_chars` bounds a call that asks for more.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.transport.mcp_schemas import listing_hash
from tests.integration._eventually import eventually
from tests.integration._resources import (
    audit_rows,
    past_rate_limit,
    past_rate_limit_sync,
    settled_audit_rows,
    unique_org,
)

pytestmark = pytest.mark.asyncio

REPLY_CHARS = 20_000
DOC = "docs/runbook.md"
LONG_DOC = "docs/ledger.md"
DOC_TEXT = "The deploy window is Tuesday. Rollbacks need a second reviewer."
LONG_TEXT = "".join(
    f"Entry {n}: the café ledger notes shift {n} at the north gate.\r\n" for n in range(1, 4_000)
)[:200_000]
MAX_PAGES = 60
# The namespaces a token reads for the wide search, past the memory fan-out's default limit.
FANOUT = 200
# A live query's answer names the request that made it.
REQUEST_ID = re.compile(r'"request_id":\s*"[^"]*"')


@dataclass
class Tenant:
    base: str
    org: str
    ns: str
    token: str

    def post(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"org": self.org, "namespace": self.ns, **body}
        r = past_rate_limit_sync(
            lambda: httpx.post(f"{self.base}/v1/{op}", json=payload, headers=headers, timeout=120)
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def mcp(self, method: str, params: dict[str, Any], query: str) -> dict[str, Any]:
        """One raw JSON-RPC request on `/mcp?<query>`: its `result`."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        async with httpx.AsyncClient(base_url=self.base, timeout=120) as c:
            r = await past_rate_limit(lambda: c.post(f"/mcp?{query}", json=body, headers=headers))
        assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
        return dict(r.json()["result"])

    async def listing(self, query: str) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page = await self.mcp("tools/list", {"cursor": cursor} if cursor else {}, query)
            tools.extend(page["tools"])
            if not (cursor := page.get("nextCursor")):
                return tools

    async def text(self, name: str, arguments: dict[str, Any], query: str) -> str:
        result = await self.mcp("tools/call", {"name": name, "arguments": arguments}, query)
        return "\n".join(c["text"] for c in result["content"] if c.get("type") == "text")


@pytest.fixture(scope="module")
def tenant(control_plane_url: str) -> Tenant:
    # Module-scoped, so the documents are added once: it mints as `mint_test_token` does
    # (a function-scoped fixture), a service account's token.
    from server.auth.jwt import mint_token

    org, ns = unique_org("toolset-tools"), f"kb-{uuid.uuid4().hex[:8]}"
    token = mint_token(
        subject="toolset-tools",
        org=org,
        namespaces=[ns],
        roles=["writer"],
        ttl_seconds=1800,
        is_service_account=True,
    )
    space = Tenant(control_plane_url, org, ns, token)
    space.post("knowledge.add", {"source_uri": DOC, "title": "Runbook", "content": DOC_TEXT})
    space.post("knowledge.add", {"source_uri": LONG_DOC, "title": "Ledger", "content": LONG_TEXT})
    return space


def _agent(t: Tenant, token: str | None = None) -> Any:
    from loom import Agent

    return Agent(
        org=t.org, namespace=t.ns, agent="toolset-bot", api_key=token or t.token, base_url=t.base
    )


def _answer(text: str) -> dict[str, Any]:
    """The JSON of a tool's text, after the lines (the coverage sentence) that lead it."""
    start = 0 if text.startswith("{") else text.index("\n{") + 1
    return dict(json.loads(text[start:]))


async def test_the_definitions_and_hash_are_the_connections_listing(tenant: Tenant) -> None:
    raw = await tenant.listing("toolset=context")
    async with _agent(tenant) as agent, agent.tools(toolset="context") as tools:
        defs = tools.definitions("anthropic")
        digest = tools.listing_sha256()
    assert [(d["name"], d["description"], d["input_schema"]) for d in defs] == [
        (t["name"], t["description"], t["inputSchema"]) for t in raw
    ]
    assert digest == listing_hash(raw)


async def test_a_call_reads_the_raw_tools_call_text(tenant: Tenant) -> None:
    query = f"toolset=context&reply_chars={REPLY_CHARS}"
    # The helper fills in the Agent's namespace, which the raw call names, but on a search,
    # which reads the caller's home and own namespaces: a raw call left to the token's
    # default would answer with a note of the namespace it landed in.
    calls = [
        ("loom_fetch", {"source_uri": DOC}, {"source_uri": DOC, "namespace": tenant.ns}),
        (
            "loom_op",
            {"op": "knowledge.catalog", "arguments": {}},
            {"op": "knowledge.catalog", "arguments": {"namespace": tenant.ns}},
        ),
        ("loom_search", {"query": "deploy window"}, {"query": "deploy window"}),
    ]
    async with (
        _agent(tenant) as agent,
        agent.tools(toolset="context", reply_chars=REPLY_CHARS) as tools,
    ):
        texts: dict[str, str] = {}
        for name, arguments, sent in calls:
            texts[name] = await tools.execute(name, json.loads(json.dumps(arguments)))
            assert texts[name] == await tenant.text(name, sent, query), name
        assert DOC in texts["loom_search"]
        # An operation no source of the tenant serves, answered alike but for the id of
        # the request that answered it.
        unserved = {"calls": [{"op": f"{tenant.ns}/runbook-db/deploys"}]}
        got = await tools.execute("loom_query", json.loads(json.dumps(unserved)))
        raw = await tenant.text("loom_query", {**unserved, "namespace": tenant.ns}, query)
        assert REQUEST_ID.sub("", got) == REQUEST_ID.sub("", raw)


async def test_a_long_document_read_through_next_joins_to_the_stored_text(tenant: Tenant) -> None:
    stored = (tenant.post("knowledge.get", {"source_uri": LONG_DOC}))["content"]
    pages: list[dict[str, Any]] = []
    async with (
        _agent(tenant) as agent,
        agent.tools(toolset="context", reply_chars=REPLY_CHARS) as tools,
    ):
        call: dict[str, Any] | None = {
            "tool": "loom_fetch",
            "arguments": {"source_uri": LONG_DOC, "chars": {"start": 0, "end": None}},
        }
        while call is not None:
            assert call["tool"] == "loom_fetch" and len(pages) < MAX_PAGES, call
            text = await tools.execute(call["tool"], call["arguments"])
            assert len(text) <= REPLY_CHARS
            pages.append(json.loads(text))
            call = (pages[-1].get("cut") or {}).get("next")
    assert len(pages) > 1
    assert "".join(p["content"] for p in pages) == stored
    assert pages[-1]["complete"] is True


async def test_a_write_on_context_is_refused_with_the_toolset_that_serves_it(
    tenant: Tenant,
) -> None:
    from loom.errors import LoomError

    planted = {"op": "memory.set", "arguments": {"memory_key": "planted", "value": "x"}}
    async with _agent(tenant) as agent:
        async with agent.tools(toolset="context") as tools:
            refusal = await tools.execute("loom_op", dict(planted))
        assert "core+context" in refusal
        async with agent.tools(toolset="context", raise_errors=True) as raising:
            with pytest.raises(LoomError) as raised:
                await raising.execute("loom_op", dict(planted))
        assert raised.value.code == "UNKNOWN_OP"
    got = tenant.post("memory.get", {"agent": "toolset-bot", "memory_key": "planted"})
    assert not got.get("found")


async def test_a_search_over_200_namespaces_fans_out_past_its_limit(
    tenant: Tenant, mint_test_token: Any
) -> None:
    """A search through the helper spans the token's namespaces until its fan-out limit,
    and its default coverage view says how each leg read, not which vector index method
    each namespace used, so the block stays short however wide the search."""
    others = [f"{tenant.ns}-{n}" for n in range(1, FANOUT)]
    token = mint_test_token(
        org=tenant.org, namespaces=[tenant.ns, *others], subject="toolset-tools", ttl_seconds=1800
    )
    async with _agent(tenant, token) as agent, agent.tools(toolset="context") as tools:
        text = await tools.execute("loom_search", {"query": "deploy window"})
    legs = _answer(text)["coverage"]["legs"]
    memory = next(leg for leg in legs if leg["leg"] == "memory")
    # The fan-out reached past its limit, so the search spanned the token's namespaces.
    assert (memory["state"], memory["reason"]) == ("partial", "fanout_limit")
    # No leg reports a vector entry in any view yet; a default view that listed one per
    # namespace would grow with the fan-out.
    assert [leg["leg"] for leg in legs if "vector" in leg] == []


# Writes of every kind, and the assistant's question, which is not idempotent: each with
# arguments it would run with on a connection that routes it.
_REFUSED = {
    "memory.set": {"memory_key": "planted", "value": "x"},
    "memory.delete": {"memory_key": "kept"},
    "knowledge.source.exclude": {"name": "notes", "add": [DOC]},
    "grants.revoke": {"subject": "reader@example.com"},
    "namespace.register": {"description": "renamed"},
    "assistant.ask": {"question": "what is the deploy window?"},
}


async def test_a_viewers_read_is_served_and_every_write_and_ask_is_refused_unchanged(
    tenant: Tenant, ch_client: Any
) -> None:
    """Through the helper on `context`: a viewer's `insights.query` through `loom_op` is
    served as an MCP client of the connection reads it, and a writer's writes and question
    each answer the refusal that names `core+context` (raised with `raise_errors`) while
    the memory, the grants and the audit log stay as they were."""
    from loom.errors import LoomError

    from server.auth.jwt import mint_token

    kept = tenant.post(
        "memory.set", {"agent": "toolset-bot", "memory_key": "kept", "value": "the window holds"}
    )
    admin = mint_token(
        subject="toolset-admin",
        org=tenant.org,
        namespaces=[tenant.ns],
        roles=["admin"],
        ttl_seconds=600,
    )
    admin_tenant = Tenant(tenant.base, tenant.org, tenant.ns, admin)
    granted = {"subject": "reader@example.com", "role": "viewer"}
    admin_tenant.post("grants.create", granted)
    grants_before = admin_tenant.post("grants.list", {})["rows"]
    audit_before = await settled_audit_rows(ch_client, tenant.org)

    viewer = Tenant(
        tenant.base,
        tenant.org,
        tenant.ns,
        mint_token(
            subject="toolset-viewer",
            org=tenant.org,
            namespaces=[tenant.ns],
            roles=["viewer"],
            ttl_seconds=600,
        ),
    )
    query = {"op": "insights.query", "arguments": {"sql": "SELECT 1 AS one"}}
    async with _agent(viewer) as agent, agent.tools(toolset="context") as tools:
        served = await tools.execute("loom_op", dict(query))
    assert "core+context" not in served
    assert served == await viewer.text("loom_op", query, "toolset=context")

    async with _agent(tenant) as agent:
        async with agent.tools(toolset="context") as tools:
            for op, arguments in _REFUSED.items():
                refusal = await tools.execute("loom_op", {"op": op, "arguments": arguments})
                assert "core+context" in refusal, (op, refusal)
        async with agent.tools(toolset="context", raise_errors=True) as raising:
            for op, arguments in _REFUSED.items():
                with pytest.raises(LoomError) as raised:
                    await raising.execute("loom_op", {"op": op, "arguments": arguments})
                assert raised.value.code == "UNKNOWN_OP", op

    after = tenant.post("memory.get", {"agent": "toolset-bot", "memory_key": "kept"})
    assert (after["found"], after["value"], after["version"]) == (
        True,
        "the window holds",
        kept["version"],
    )
    planted = tenant.post("memory.get", {"agent": "toolset-bot", "memory_key": "planted"})
    assert not planted.get("found")
    assert admin_tenant.post("grants.list", {})["rows"] == grants_before
    assert audit_rows(ch_client, tenant.org) == audit_before


async def test_the_ledger_rows_name_the_agent_its_run_the_scope_and_the_turn(
    tenant: Tenant, ch_client: Any
) -> None:
    prompt_id = f"turn-{uuid.uuid4().hex[:12]}"
    since = datetime.now(UTC) - timedelta(minutes=5)
    async with (
        _agent(tenant) as agent,
        agent.tools(toolset="context", user_id="u-ledger", session_id="s-ledger") as tools,
        agent.run_scope(goal="answer from the runbook") as run,
    ):
        await tools.execute(
            "loom_search", {"query": "deploy window"}, prompt_id=prompt_id, tool_call_id="t-1"
        )
        await tools.execute(
            "loom_fetch", {"source_uri": DOC}, prompt_id=prompt_id, tool_call_id="t-2"
        )

    async def rows() -> list[tuple[Any, ...]] | None:
        found = ch_client.query(
            "SELECT agent, namespace, run_id, user_id, session_id, prompt_id, tool_call_id"
            " FROM loom.agent_events"
            " WHERE org = {org:String} AND ts >= {since:DateTime64(3, 'UTC')}"
            " AND prompt_id = {prompt:String} AND kind = 'request' ORDER BY tool_call_id",
            parameters={
                "org": tenant.org,
                "since": since.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                "prompt": prompt_id,
            },
        ).result_rows
        return [tuple(r) for r in found] if len(found) >= 2 else None

    found = await eventually(rows, max_wait=20.0, description="the two calls' ledger rows")
    assert run.run_id
    assert found == [
        ("toolset-bot", tenant.ns, run.run_id, "u-ledger", "s-ledger", prompt_id, "t-1"),
        ("toolset-bot", tenant.ns, run.run_id, "u-ledger", "s-ledger", prompt_id, "t-2"),
    ]


async def test_the_connection_reply_chars_bounds_a_call_that_asks_for_more(
    tenant: Tenant,
) -> None:
    async with (
        _agent(tenant) as agent,
        agent.tools(toolset="context", reply_chars=REPLY_CHARS) as tools,
    ):
        text = await tools.execute("loom_fetch", {"source_uri": LONG_DOC, "reply_chars": 40_000})
    assert len(text) <= REPLY_CHARS
    applied = json.loads(text)["applied"]
    assert any(
        a["field"] == "reply_chars" and a["requested"] == 40_000 and a["served"] == REPLY_CHARS
        for a in applied
    ), applied

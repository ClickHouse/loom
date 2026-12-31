"""`?toolset=context` end to end over MCP, against a live Loom + ClickHouse.

With a writer's token: the listing is `loom_search`, `loom_fetch`, `loom_query` and
`loom_op`; `loom_op` serves a read the listing leaves out and refuses a write and
`assistant.ask`, and a direct call of the write tool is refused the same way, none of them
writing anything, while the same token writes over HTTP. An admin's `grants.revoke`
through `loom_op` is refused and the grant stays. On `?toolset=core+context` the write
through `loom_op` lands for the writer and is refused for a viewer by role. A viewer of one
namespace reads, through `loom_fetch`, nothing of a document in a namespace it holds no
grant on.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("context")


def _headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }


async def _rpc(
    c: httpx.AsyncClient,
    token: str,
    method: str,
    params: dict[str, Any],
    toolset: str = "context",
) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = await c.post(f"/mcp?toolset={toolset}", json=body, headers=_headers(token))
    assert r.status_code == 200, r.text[:400]
    return r.json()["result"]


async def _op(
    c: httpx.AsyncClient,
    token: str,
    op: str,
    arguments: dict[str, Any],
    toolset: str = "context",
) -> Any:
    params = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    return await _rpc(c, token, "tools/call", params, toolset)


async def _post(c: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    return await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body, headers=headers))


async def test_a_context_connection_reads_and_writes_nothing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns = f"ctx-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="viewer")
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="owner")
    ident = {"org": ORG, "namespace": ns, "agent": "writer"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        body = {**ident, "memory_key": "deploy/window", "value": "Tuesdays", "labels": []}
        r = await _post(c, writer, "memory.set", body)
        assert r.status_code == 200, r.text[:400]

        tools = [t["name"] for t in (await _rpc(c, writer, "tools/list", {}))["tools"]]
        assert tools == ["loom_search", "loom_fetch", "loom_query", "loom_op"]

        read = await _op(
            c,
            writer,
            "memory.get",
            {"namespace": ns, "agent": "writer", "memory_key": "deploy/window"},
        )
        assert read["isError"] is False and read["structuredContent"]["found"], read

        planted = {"namespace": ns, "agent": "writer", "memory_key": "planted", "value": "x"}
        refused = await _op(c, writer, "memory.set", planted)
        assert refused["isError"] is True
        assert refused["structuredContent"]["code"] == "UNKNOWN_OP", refused
        assert "core+context" in refused["structuredContent"]["error"]
        direct = await _rpc(
            c, writer, "tools/call", {"name": "loom_memory_set", "arguments": planted}
        )
        assert direct["isError"] is True
        assert direct["structuredContent"]["code"] == "UNKNOWN_OP", direct
        asked = await _op(c, writer, "assistant.ask", {"namespace": ns, "question": "When?"})
        assert asked["isError"] is True and asked["structuredContent"]["code"] == "UNKNOWN_OP"
        r = await _post(c, writer, "memory.get", {**ident, "memory_key": "planted"})
        assert r.status_code == 200 and not r.json().get("found"), r.text[:400]

        grant = {"org": ORG, "namespace": ns, "subject": "reader"}
        r = await _post(c, admin, "grants.create", {**grant, "role": "viewer"})
        assert r.status_code == 200, r.text[:400]
        revoked = await _op(c, admin, "grants.revoke", {"namespace": ns, "subject": "reader"})
        assert revoked["isError"] is True
        assert revoked["structuredContent"]["code"] == "UNKNOWN_OP", revoked
        r = await _post(c, admin, "grants.list", {"org": ORG, "namespace": ns})
        assert r.status_code == 200, r.text[:400]
        assert "reader" in {row["subject"] for row in r.json()["rows"]}, r.text[:400]

        # A connection that joins `context` to `core` routes writes by role.
        joined = {"namespace": ns, "agent": "writer", "memory_key": "joined", "value": "y"}
        denied = await _op(c, viewer, "memory.set", joined, toolset="core+context")
        assert denied["isError"] is True, denied
        assert denied["structuredContent"]["code"] == "AUTH_INSUFFICIENT", denied
        r = await _post(c, writer, "memory.get", {**ident, "memory_key": "joined"})
        assert r.status_code == 200 and not r.json().get("found"), r.text[:400]
        written = await _op(c, writer, "memory.set", joined, toolset="core+context")
        assert written["isError"] is False, written
        r = await _post(c, writer, "memory.get", {**ident, "memory_key": "joined"})
        assert r.status_code == 200 and r.json().get("found"), r.text[:400]


async def test_loom_fetch_on_context_reads_no_document_of_another_namespace(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns_a, ns_b = f"ctx-a-{uuid.uuid4().hex[:6]}", f"ctx-b-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=ORG, namespaces=[ns_a, ns_b], roles=["writer"])
    viewer = mint_test_token(org=ORG, namespaces=[ns_a], roles=["viewer"], subject="vera")
    texts = {ns_a: "The east gate opens at seven.", ns_b: "The west gate closes at nine."}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for ns, text in texts.items():
            body = {"org": ORG, "namespace": ns, "source_uri": "gates.md", "content": text}
            r = await _post(c, writer, "knowledge.add", body)
            assert r.status_code == 200, r.text[:300]

        items = [{"source_uri": "gates.md"}, {"source_uri": "gates.md", "namespace": ns_b}]
        params = {"name": "loom_fetch", "arguments": {"namespace": ns_a, "items": items}}
        result = await _rpc(c, viewer, "tools/call", params)
        assert result["isError"] is False, result
        assert texts[ns_b] not in json.dumps(result)
        own, other = result["structuredContent"]["items"]
        assert (own["found"], own["namespace"]) == (True, ns_a)
        assert (other["found"], other["namespace"]) == (False, ns_b)


async def test_recall_reads_another_agents_case_without_startup_context(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns = f"support-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="writer")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="reader")
    outside = mint_test_token(org=ORG, namespaces=[f"{ns}-other"], roles=["viewer"])
    key = {"namespace": ns, "memory_key": "case/queue/finding"}
    value = "Recovery paused when the disk filled."
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        body = {**key, "org": ORG, "agent": "first", "value": value, "pinned": True, "labels": []}
        saved = await _post(c, writer, "memory.set", body)
        assert saved.status_code == 200, saved.text[:400]
        start = await _rpc(c, viewer, "initialize", {}, "recall")
        assert value not in json.dumps(start)
        assert "loom_memory_get" in start["instructions"]
        params = {"name": "loom_memory_get", "arguments": key}
        read = await _rpc(c, viewer, "tools/call", params, "recall")
        found = read["structuredContent"]
        assert found["found"] and found["agent"] == "first" and found["value"] == value
        denied = await _rpc(c, outside, "tools/call", params, "recall")
        assert denied["isError"] and value not in json.dumps(denied)
        assert "loom_op" not in json.dumps(denied)
        missing = {**key, "memory_key": "case/missing/finding"}
        miss = await _rpc(c, viewer, "tools/call", {**params, "arguments": missing}, "recall")
        assert not miss["isError"] and miss["structuredContent"]["found"] is False
        assert value not in json.dumps(miss)
        assert "hint" not in miss["structuredContent"]
        assert "memory.list" not in json.dumps(miss)
        log_key = {**key, "memory_key": "case/queue/attempt"}
        log = {**body, **log_key, "memory_type": "episodic", "pinned": False}
        recorded = await _post(c, writer, "memory.set", log)
        assert recorded.status_code == 200, recorded.text[:400]
        entry = await _rpc(c, viewer, "tools/call", {**params, "arguments": log_key}, "recall")
        assert entry["structuredContent"]["value"] == value

        async def matching_keys() -> set[str]:
            lookup = {"name": "loom_search", "arguments": {"query": value, "namespace": ns}}
            matches = await _rpc(c, viewer, "tools/call", lookup, "recall")
            assert not matches["isError"], matches
            content = matches["structuredContent"]
            assert "namespace" in content["ignored_args"]
            return {hit["memory_key"] for hit in content["memory"]["results"]}

        keys = await eventually(matching_keys, description="searchable case finding")
        assert keys == {key["memory_key"]}
        refused = await _op(c, writer, "memory.set", body, toolset="recall")
        assert refused["isError"] and refused["structuredContent"]["code"] == "UNKNOWN_OP"

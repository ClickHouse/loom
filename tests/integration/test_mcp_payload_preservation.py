"""A stored JSON value is identical through HTTP and both MCP result channels."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

VALUE = {
    "recipe": "heat the oven",
    "explanation": "customer data",
    "distance": 12,
    "session_id": "customer-session",
    "nested": {"embedding_model": "customer-model", "empty": {}, "nullable": None},
    "items": [{"recipe": "serve warm", "empty": [], "nullable": None}],
    "empty_string": "",
    "empty_list": [],
    "empty_object": {},
    "nullable": None,
    "zero": 0,
    "disabled": False,
    "created_at": "1970-01-01",
}


async def _tool(client: httpx.AsyncClient, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        "/mcp?toolset=coding",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "error" not in body, body
    result = body["result"]
    assert result["isError"] is False, result
    text = json.loads(result["content"][0]["text"])
    assert text == result["structuredContent"]
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [VALUE, [VALUE], "", [], {}, 0, False])
async def test_stored_value_roundtrip(control_plane_url: str, mint_test_token, value: Any) -> None:
    org = unique_org("mcp-payload")
    identity = {
        "org": org,
        "namespace": "roundtrip",
        "agent": "payload-test",
        "memory_key": "original",
    }
    token = mint_test_token(org=org, namespaces=["roundtrip"])
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=30,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        written = await client.post(
            "/v1/memory.set",
            json={**identity, "value": value, "sensitivity": "high"},
        )
        assert written.status_code == 200, written.text
        http = await client.post("/v1/memory.get", json=identity)
        assert http.status_code == 200, http.text
        assert http.json()["found"] is True
        assert http.json()["value"] == value
        for explain in (False, True):
            result = await _tool(client, "loom_memory_get", {**identity, "explain": explain})
            assert result["structuredContent"]["found"] is True
            assert result["structuredContent"]["value"] == value


@pytest.mark.asyncio
async def test_json_survives_other_reads_and_a_new_version(
    control_plane_url: str, mint_test_token
) -> None:
    org = unique_org("mcp-payload-reads")
    scope = {"org": org, "namespace": "roundtrip", "agent": "payload-test"}
    identity = {**scope, "memory_key": "recipe"}
    token = mint_test_token(org=org, namespaces=["roundtrip"])
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=30,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        written = await client.post(
            "/v1/memory.set", json={**identity, "value": VALUE, "sensitivity": "low"}
        )
        assert written.status_code == 200, written.text
        memory_id = written.json()["memory_id"]
        reads = [
            ("memory.get_by_id", {"org": org, "memory_id": memory_id}, ("value",)),
            (
                "memory.bulk_get",
                {**scope, "memory_keys": ["recipe"]},
                ("results", "recipe", "value"),
            ),
            ("memory.history", identity, ("rows", 0, "value")),
            ("memory.list", scope, ("entries", 0, "value")),
        ]
        for operation, arguments, path in reads:
            response = await client.post(f"/v1/{operation}", json=arguments)
            assert response.status_code == 200, response.text
            bodies = [response.json()]
            # bulk_get is intentionally hidden from MCP; its shaping is covered by unit tests.
            if operation != "memory.bulk_get":
                result = await _tool(client, "loom_op", {"op": operation, "arguments": arguments})
                bodies.append(result["structuredContent"])
            for body in bodies:
                value = body
                for key in path:
                    value = value[key]
                assert value == VALUE
        updated = await client.post(
            "/v1/memory.update_by_id",
            json={"org": org, "memory_id": memory_id, "tags": ["retained"]},
        )
        assert updated.status_code == 200, updated.text
        reread = await client.post("/v1/memory.get", json=identity)
        assert reread.status_code == 200, reread.text
        assert reread.json()["tags"] == ["retained"]
        assert reread.json()["value"] == VALUE


@pytest.mark.parametrize("value", [{"who": "ana", "until": None}, {"who": "ana", "extra": {}}])
async def test_bulk_and_citation_tokens_accept_conditional_writes(
    control_plane_url: str, mint_test_token, value: Any
) -> None:
    org = unique_org("read-tokens")
    scope = {"org": org, "namespace": "tokens", "agent": "writer"}
    identity = {**scope, "memory_key": "oncall"}
    token = mint_test_token(org=org, namespaces=["tokens"])
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=30,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        written = await client.post("/v1/memory.set", json={**identity, "value": value})
        assert written.status_code == 200, written.text
        point = await client.post("/v1/memory.get", json=identity)
        bulk = await client.post("/v1/memory.bulk_get", json={**scope, "memory_keys": ["oncall"]})
        report = await client.post(
            "/v1/memory.inspect", json={**scope, "subject": "agent", "id": "writer"}
        )
        for response in (point, bulk, report):
            assert response.status_code == 200, response.text
        got = point.json()
        batched = bulk.json()["results"]["oncall"]
        cited = report.json()["own"]["newest"][0]
        assert got["value"] == batched["value"] == value
        assert got["content_sha256"] == batched["content_sha256"] == cited["content_sha256"]
        assert got["version"] == batched["version"] == cited["version"]
        revised = {**value, "who": "bea"}
        updated = await client.post(
            "/v1/memory.set",
            json={**identity, "value": revised, "if_match_sha256": batched["content_sha256"]},
        )
        assert updated.status_code == 200, updated.text
        stale = await client.post(
            "/v1/memory.set",
            json={**identity, "value": value, "if_match_sha256": cited["content_sha256"]},
        )
        assert stale.status_code == 409, stale.text
        reread = await client.post("/v1/memory.get", json=identity)
        assert reread.json()["value"] == revised

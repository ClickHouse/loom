"""Profile schemas and write receipts survive cross-transport retries."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

SCHEMA = {
    "type": "object",
    "properties": {
        name: {"type": "string", "description": "User preference"}
        for name in ("recipe", "session_id", "timezone")
    },
}


async def _call(client, transport, operation, arguments, key=""):
    if transport == "http":
        response = await client.post(
            f"/v1/{operation}",
            json=arguments,
            headers={"Idempotency-Key": key} if key else {},
        )
        assert response.status_code == 200, response.text
        return response.json(), response.headers.get("X-Idempotent-Replay") == "true"
    response = await client.post(
        "/mcp?toolset=coding",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "loom_op",
                "arguments": {
                    "op": operation,
                    "arguments": {**arguments, **({"_idempotency_key": key} if key else {})},
                },
            },
        },
    )
    assert response.status_code == 200, response.text
    rpc = response.json()
    assert "error" not in rpc, rpc
    result = rpc["result"]
    assert result["isError"] is False, result
    body = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == body
    return body, result.get("_meta", {}).get("idempotentReplay") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["http", "mcp"])
@pytest.mark.parametrize("explain", [False, True])
async def test_schema_set_get_clear_and_replay(
    control_plane_url: str, mint_test_token, first: str, explain: bool
) -> None:
    org = unique_org("schema-payload")
    scope = {"org": org, "namespace": "schema", "explain": explain}
    token = mint_test_token(org=org, namespaces=["schema"], roles=["admin"])
    other = "mcp" if first == "http" else "http"
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=30,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        args = {**scope, "json_schema": SCHEMA}
        body, _ = await _call(client, first, "profile_schema.set", args, "schema-set")
        assert body["json_schema"] == SCHEMA

        async def replay():
            body, hit = await _call(client, other, "profile_schema.set", args, "schema-set")
            assert body["json_schema"] == SCHEMA
            return body if hit else None

        await eventually(replay, description="schema set replay")
        for transport in ("http", "mcp"):
            body, _ = await _call(client, transport, "profile_schema.get", scope)
            assert body["json_schema"] == SCHEMA
        cleared, _ = await _call(client, first, "profile_schema.clear", scope, "schema-clear")
        assert cleared["json_schema"] == SCHEMA

        async def replay_clear():
            body, hit = await _call(client, other, "profile_schema.clear", scope, "schema-clear")
            assert body["json_schema"] == SCHEMA
            return body if hit else None

        await eventually(replay_clear, description="schema clear replay")
        for transport in ("http", "mcp"):
            body, _ = await _call(client, transport, "profile_schema.get", scope)
            assert body["found"] is False
            assert body["json_schema"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["http", "mcp"])
async def test_memory_write_receipt_replay_has_the_receivers_integer_type(
    control_plane_url: str, mint_test_token, first: str
) -> None:
    org = unique_org("receipt-payload")
    scope = {"org": org, "namespace": "receipt", "agent": "test"}
    value: Any = {
        "recipe": "user value",
        "integer": 2**60,
        "created_at": "1970-01-01",
        "nullable": None,
        "empty": {},
    }
    args = {**scope, "memory_key": "original", "value": value, "sensitivity": "high"}
    token = mint_test_token(org=org, namespaces=["receipt"])
    other = "mcp" if first == "http" else "http"
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=30,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        original, _ = await _call(client, first, "memory.set", args, "write")
        version = int(original["version"])
        assert version > 2**53

        async def replay():
            body, hit = await _call(client, other, "memory.set", args, "write")
            assert body["version"] == (str(version) if other == "mcp" else version)
            assert body["memory_id"] == original["memory_id"]
            return body if hit else None

        await eventually(replay, description="memory write receipt replay")
        for transport in ("http", "mcp"):
            body, _ = await _call(
                client, transport, "memory.get", scope | {"memory_key": "original"}
            )
            assert body["value"] == value

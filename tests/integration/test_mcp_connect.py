"""The dashboard's setup URLs work across independent MCP clients."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_GUIDED = "/mcp?toolset=recall&schema_profile=compact&connect="
_READER = _GUIDED + "notes"
_READS = {"loom_memory_get", "loom_search"}
_WRITES = {"loom_memory_set", "loom_memory_update"}
_CODE = {
    "loom_code_search",
    "loom_code_grep",
    "loom_code_symbol",
    "loom_code_read",
    "loom_code_callers",
    "loom_code_impact",
}


async def _rpc(client: httpx.AsyncClient, url: str, method: str, **params: Any) -> Any:
    response = await client.post(
        url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )
    response.raise_for_status()
    return response.json()["result"]


@pytest.mark.parametrize(
    ("route", "additions"),
    [
        (_READER, set()),
        (_GUIDED + "notes-save", _WRITES),
        (_GUIDED + "project", _CODE),
        (_GUIDED + "project-save", _CODE | _WRITES),
    ],
)
async def test_connection_tools(control_plane_url: str, mint_test_token: Any, route, additions):
    org = unique_org("guided")
    token = mint_test_token(org=org, namespaces=["support", "code-demo"], roles=["writer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": "Bearer " + token}
    ) as client:
        client.headers["X-Loom-Code-Scope"] = f"{org}/code-demo"
        result = await _rpc(client, route, "tools/list")
        assert {t["name"] for t in result["tools"]} == _READS | additions
        start = await _rpc(
            client, route, "initialize", protocolVersion="2025-11-25", capabilities={}
        )
        assert start["capabilities"] == {"tools": {}}
        text = start["instructions"]
        assert ("read-only" in text) == ("loom_memory_set" not in additions)
        assert ("index" in text) == ("loom_code_read" in additions)
        assert "loom_op" not in text
        if "loom_code_read" in additions:
            assert "code-demo" in text
        if "loom_memory_set" in additions:
            fields = next(t for t in result["tools"] if t["name"] == "loom_memory_set")
            assert {"agent", "user_id", "session_id", "labels"} <= fields["inputSchema"][
                "properties"
            ].keys()
        for name in {
            "loom_op",
            "loom_memory_delete",
            "loom_activate",
            "loom_memory_set",
            "loom_code_read",
        } - additions:
            call = await _rpc(
                client, route, "tools/call", name=name, arguments={"op": "memory.delete"}
            )
            assert call["isError"] and call["structuredContent"]["code"] == "UNKNOWN_OP"


async def test_agent_handoff(control_plane_url: str, mint_test_token: Any) -> None:
    org = unique_org("handoff")
    ns = "team"

    def credentials(subject: str, role: str):
        token = mint_test_token(org=org, subject=subject, namespaces=[ns], roles=[role])
        return {"Authorization": "Bearer " + token}

    args = {
        "namespace": ns,
        "agent": "handoff",
        "memory_key": "cases/OPS-42",
        "session_id": "-",
        "user_id": "-",
    }
    note = {"topic": "OPS-42", "lead": "Verify the mounted volume."}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers=credentials("writer", "writer"), timeout=15
    ) as writer:
        sample = {**args, "value": note, "labels": [], "if_match_sha256": "absent"}
        listed = await _rpc(writer, _GUIDED + "notes-save", "tools/list")
        tool = next(t for t in listed["tools"] if t["name"] == "loom_memory_set")
        assert sample.keys() <= tool["inputSchema"]["properties"].keys()
        save = await _rpc(
            writer,
            _GUIDED + "notes-save",
            "tools/call",
            name="loom_memory_set",
            arguments=sample,
        )
        assert not save["isError"], save
        saved = save["structuredContent"]
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers=credentials("reader", "viewer"), timeout=15
    ) as reader:
        load = await _rpc(reader, _READER, "tools/call", name="loom_memory_get", arguments=args)
        assert not load["isError"], load
        found = load["structuredContent"]
        assert found["found"] and found["value"] == note
        assert found["memory_id"] == saved["memory_id"]
        miss = await _rpc(
            reader,
            _READER,
            "tools/call",
            name="loom_memory_get",
            arguments={**args, "memory_key": "cases/OPS-43"},
        )
        assert not miss["structuredContent"]["found"]
        denied = await _rpc(
            reader,
            _GUIDED + "notes-save",
            "tools/call",
            name="loom_memory_set",
            arguments={
                **args,
                "memory_key": "cases/OPS-43",
                "org": org,
                "value": note,
                "labels": [],
                "memory_type": "episodic",
                "if_match_sha256": "absent",
            },
        )
        assert denied["isError"] and denied["structuredContent"]["code"] == "AUTH_INSUFFICIENT", (
            denied
        )


async def test_correct_one_of_two_shared_findings(
    control_plane_url: str, mint_test_token: Any
) -> None:
    token = mint_test_token(org=unique_org("correction"), namespaces=["team"], roles=["writer"])
    route = _GUIDED + "notes-save"
    key = {"namespace": "team", "memory_key": "shared-case", "user_id": "-", "session_id": "-"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": "Bearer " + token}, timeout=20
    ) as writer:
        listing = await _rpc(writer, route, "tools/list")
        tool = next(t for t in listing["tools"] if t["name"] == "loom_memory_update")
        for agent in ("one", "two"):
            saved = await _rpc(
                writer,
                route,
                "tools/call",
                name="loom_memory_set",
                arguments={
                    **key,
                    "agent": agent,
                    "value": agent,
                    "labels": [],
                    "if_match_sha256": "absent",
                },
            )
            assert not saved["isError"], saved
        update = {**key, "agent": "two", "value": "corrected"}
        assert update.keys() <= tool["inputSchema"]["properties"].keys()
        result = await _rpc(
            writer, route, "tools/call", name="loom_memory_update", arguments=update
        )
        assert not result["isError"] and result["structuredContent"]["updated"], result
        for agent, value in (("one", "one"), ("two", "corrected")):
            read = await _rpc(
                writer,
                route,
                "tools/call",
                name="loom_memory_get",
                arguments={**key, "agent": agent},
            )
            assert read["structuredContent"]["value"] == value

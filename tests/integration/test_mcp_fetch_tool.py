"""`knowledge.get` over MCP by its tool name, against a running server and its
ClickHouse: every listing that carries it names it `loom_fetch`, which serves a document
the caller reads and refuses one in a namespace it does not, and a call to its former
name `loom_knowledge_get`, which no listing names, answers as any unknown tool does."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit_sync, unique_org

FORMER = "loom_knowledge_get"
TEXT = "The ferry leaves the north pier on the hour."


def _mcp(base: str, token: str, method: str, params: dict[str, Any], toolset: str) -> Any:
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{base}/mcp?toolset={toolset}", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200, r.text[:400]
    assert "error" not in r.json(), r.text[:400]
    return r.json()["result"]


@pytest.mark.parametrize("toolset", ["all", "readonly", "assistant"])
def test_the_fetch_tool_answers_and_its_former_name_is_an_unknown_tool(
    control_plane_url: str, mint_test_token: Any, toolset: str
) -> None:
    org = unique_org("fetchtool")
    ns, other = f"kb-{uuid.uuid4().hex[:8]}", f"kb-{uuid.uuid4().hex[:8]}"
    writer = mint_test_token(org=org, namespaces=[ns, other], roles=["writer"], subject="w")
    reader = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="r")
    for space in (ns, other):
        r = past_rate_limit_sync(
            lambda space=space: httpx.post(
                f"{control_plane_url}/v1/knowledge.add",
                json={"org": org, "namespace": space, "source_uri": "doc://ferry", "content": TEXT},
                headers={"Authorization": f"Bearer {writer}"},
                timeout=60,
            )
        )
        assert r.status_code == 200, r.text[:400]

    listed = _mcp(control_plane_url, reader, "tools/list", {}, toolset)
    names = {tool["name"] for tool in listed["tools"]}
    assert "loom_fetch" in names and FORMER not in names

    def call(tool: str, namespace: str) -> dict[str, Any]:
        params = {"name": tool, "arguments": {"namespace": namespace, "source_uri": "doc://ferry"}}
        return dict(_mcp(control_plane_url, reader, "tools/call", params, toolset))

    readable = call("loom_fetch", ns)
    assert readable["isError"] is False, readable
    assert readable["structuredContent"]["content"] == TEXT
    # A namespace the reader holds no grant on is refused.
    unread = call("loom_fetch", other)
    assert TEXT not in str(unread), unread
    # The former name runs nothing: it is refused as a name no op answers to.
    for named in (FORMER, "loom_no_such_tool"):
        refused = call(named, ns)
        assert refused["isError"] is True, refused
        assert refused["structuredContent"]["code"] == "UNKNOWN_OP", refused
        assert TEXT not in str(refused), refused

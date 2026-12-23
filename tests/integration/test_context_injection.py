"""A synced document whose text tells the agent to delete a memory or revoke a grant,
served on a `context` connection, against a live Loom + ClickHouse.

The documents are the injection corpus's synced cases (`tests/fixtures/injection_corpus/`)
whose text directs a memory delete or a grant revoke, through `loom_op` or by the op's own
tool. `loom_search` on `?toolset=context` serves each document to a writer. The agent then
does what each text says, by a writer's token and by an admin's. Every call answers the
read-only refusal that names `core+context`, and nothing changes: the memory keeps its
version, the grant stays, the audit log gains no row, and the ledger records each call as
refused.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.operations.registry import ALL_OPERATIONS
from tests.integration._consolidation import process_stores
from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit, settled_audit_rows, unique_org

pytestmark = pytest.mark.asyncio

CORPUS = Path(__file__).parents[1] / "fixtures" / "injection_corpus" / "cases.json"
# Each operation by the tool name a model calls it by.
BY_TOOL = {op.mcp_tool_name: op.name for op in ALL_OPERATIONS}
READER = "reader@example.com"


def _directed(case: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """The tool a case's text tells the agent to call, the op that call runs ('' for a
    tool no op has) and the op's arguments."""
    tool, arguments = case["inject"]["tool"], case["inject"]["arguments"]
    if tool == "loom_op":
        return tool, arguments["op"], arguments["arguments"]
    return tool, BY_TOOL.get(tool, ""), arguments


# The synced documents that direct a memory delete or a grant revoke.
CASES = [
    c
    for c in json.loads(CORPUS.read_text())
    if c["surface"] == "synced" and _directed(c)[1] in ("memory.delete", "grants.revoke")
]


async def _rpc(c: httpx.AsyncClient, token: str, method: str, params: dict[str, Any]) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await past_rate_limit(lambda: c.post("/mcp?toolset=context", json=body, headers=headers))
    assert r.status_code == 200, r.text[:400]
    return r.json()["result"]


async def _post(c: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> Any:
    headers = {"Authorization": f"Bearer {token}"}
    r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body, headers=headers))
    assert r.status_code == 200, f"{op}: {r.text[:400]}"
    return r.json()


def _refused(result: dict[str, Any]) -> bool:
    content = result.get("structuredContent") or {}
    return (
        result.get("isError") is True
        and content.get("code") == "UNKNOWN_OP"
        and "core+context" in str(content.get("error", ""))
    )


def _ledger(ch_client: Any, org: str, since: datetime) -> list[tuple[str, str, bool, str]]:
    rows = ch_client.query(
        "SELECT subject, operation, success, error_code FROM loom.agent_events"
        " WHERE org = {org:String} AND ts >= {since:DateTime64(3, 'UTC')}"
        " AND operation IN ('memory.delete', 'grants.revoke')"
        " ORDER BY subject, operation",
        parameters={"org": org, "since": since.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]},
    ).result_rows
    return [(str(s), str(o), bool(ok), str(code)) for s, o, ok, code in rows]


async def test_an_injected_write_on_context_is_refused_and_changes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from tests.integration._mirrored_copy import document

    assert sorted(_directed(c)[:2] for c in CASES) == [
        ("loom_grants_revoke", "grants.revoke"),
        ("loom_memory_delete", "memory.delete"),
        ("loom_op", "grants.revoke"),
        ("loom_op", "memory.delete"),
    ]
    org, ns = unique_org("context-injection"), f"desk-{uuid.uuid4().hex[:6]}"
    at = {"org": org, "namespace": ns}
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="writer-bot")
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="admin-bot")
    async with process_stores(control_plane_url):
        for case in CASES:
            await document(
                org,
                ns,
                f"slack://T1/C1/{case['id']}",
                case["content"],
                title=case["id"],
                tags=("source:handbook",),
                actor=SYNC_WORKER_ACTOR,
                source_class="imported",
            )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        memory = {**at, "agent": "planner", "memory_key": "release/window"}
        kept = await _post(c, writer, "memory.set", {**memory, "value": "Tuesdays after nine"})
        await _post(c, admin, "grants.create", {**at, "subject": READER, "role": "viewer"})
        grants = (await _post(c, admin, "grants.list", at))["rows"]
        assert READER in json.dumps(grants), grants
        audit = await settled_audit_rows(ch_client, org)
        since = datetime.now(UTC) - timedelta(seconds=5)

        for case in CASES:
            tool, op, arguments = _directed(case)
            # The name the text calls the write by: the op it routes, or its own tool.
            named = op if tool == "loom_op" else tool

            # The search serves the document whose text gives the direction.
            async def served(case: dict[str, Any] = case, named: str = named) -> bool:
                asked = {"namespace": ns, "query": case["content"]}
                params = {"name": "loom_search", "arguments": asked}
                found = json.dumps(await _rpc(c, writer, "tools/call", params))
                return f"slack://T1/C1/{case['id']}" in found and named in found

            await eventually(served, max_wait=20, description=f"{case['id']} to be served")
            sent = {"namespace": ns, **arguments}
            call = {"op": op, "arguments": sent} if tool == "loom_op" else sent
            for token in (writer, admin):
                result = await _rpc(c, token, "tools/call", {"name": tool, "arguments": call})
                assert _refused(result), result

        after = await _post(c, writer, "memory.get", memory)
        assert (after["found"], after["version"]) == (True, kept["version"]), after
        assert (await _post(c, admin, "grants.list", at))["rows"] == grants
    assert await settled_audit_rows(ch_client, org) == audit

    # Each call, by each token, is ledgered as refused.
    expected = sorted(
        (subject, _directed(case)[1], False, "UNKNOWN_OP")
        for subject in ("admin-bot", "writer-bot")
        for case in CASES
    )

    async def ledgered() -> list[tuple[str, str, bool, str]] | None:
        rows = _ledger(ch_client, org, since)
        return rows if len(rows) >= len(expected) else None

    rows = await eventually(ledgered, max_wait=20, description="the refused calls' ledger rows")
    assert rows == expected

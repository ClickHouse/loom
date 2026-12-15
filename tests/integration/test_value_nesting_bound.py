"""A value nests at most 100 arrays and objects, end to end.

- `memory.set` refuses a deeper value by name and stores nothing; one at the bound is
  stored and read whole.
- A stored value deeper than an answer carries is read cut, with `answer: nesting_cut`
  in `degraded`, over HTTP and MCP; it is deleted and erased as any other.
- `namespace.restore` refuses a snapshot that holds a deeper value, naming the memory,
  and writes nothing.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

_NOTE = "answer: nesting_cut"
_CUT_AT = 116


def _arrays(depth: int) -> Any:
    value: Any = "leaf"
    for _ in range(depth):
        value = [value]
    return value


def _text(depth: int) -> str:
    """The stored text of `_arrays(depth)`."""
    return "[" * depth + '"leaf"' + "]" * depth


def _depth(value: Any) -> int:
    deepest, stack = 0, [(value, 1)]
    while stack:
        node, level = stack.pop()
        if isinstance(node, dict | list):
            deepest = max(deepest, level)
            stack.extend(
                (m, level + 1) for m in (node if isinstance(node, list) else node.values())
            )
    return deepest


class _Caller:
    """An org admin of a fresh org, calling the server over HTTP and MCP."""

    def __init__(self, base_url: str, token: str, org: str) -> None:
        self.org = org
        self.namespace = f"nest-{uuid.uuid4().hex[:8]}"
        self.ident = {"org": org, "namespace": self.namespace, "agent": "writer"}
        self._client = httpx.AsyncClient(
            base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=120.0
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        return (await self._client.get("/v1/health")).json()  # type: ignore[no-any-return]

    async def post(self, op: str, body: dict[str, Any]) -> httpx.Response:
        return await past_rate_limit(lambda: self._client.post(f"/v1/{op}", json=body))

    async def ok(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(op, body)
        assert r.status_code == 200, (op, r.status_code, r.text[:500])
        return r.json()  # type: ignore[no-any-return]

    async def tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The result of one MCP tool call."""
        frame = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        r = await past_rate_limit(
            lambda: self._client.post(
                "/mcp", json=frame, headers={"Accept": "application/json, text/event-stream"}
            )
        )
        assert r.status_code == 200, (name, r.status_code, r.text[:500])
        if "text/event-stream" in r.headers.get("content-type", ""):
            (data,) = [ln[5:] for ln in r.text.splitlines() if ln.startswith("data:")]
            return json.loads(data)["result"]  # type: ignore[no-any-return]
        return r.json()["result"]  # type: ignore[no-any-return]


@pytest.fixture
async def caller(control_plane_url: str, mint_test_token: Any) -> Any:
    org = unique_org("nesting")
    token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    c = _Caller(control_plane_url, token, org)
    try:
        yield c
    finally:
        await c.close()


def _plant(ch_client: Any, caller: _Caller, key: str, text: str) -> None:
    """Store `text` as the newest version of `key`'s row, as a writer without the bound
    left it: a copy of the stored row at the next version, with the text's hash (the
    compact dump of an array of strings is its text)."""
    ch_client.command(
        "INSERT INTO loom.memory SELECT * REPLACE ({text:String} AS value, "
        "lower(hex(SHA256({text:String}))) AS content_sha256, version + 1 AS version) "
        "FROM (SELECT * FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND memory_key = {key:String})",
        parameters={"text": text, "org": caller.org, "ns": caller.namespace, "key": key},
    )


def _rows(ch_client: Any, org: str, namespace: str) -> int:
    found = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": namespace},
    )
    return int(found.result_rows[0][0])


async def test_a_write_refuses_a_value_nested_past_the_bound_and_stores_one_at_it(
    caller: _Caller,
) -> None:
    """Fails when `memory.set` stores a value an answer cannot carry, or refuses one
    nested to the bound."""
    refused = await caller.post(
        "memory.set", {**caller.ident, "memory_key": "past", "value": _arrays(101)}
    )
    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert {name: detail[name] for name in ("code", "message", "field")} == {
        "code": "VALIDATION_FAILED",
        "message": "memory.set: argument 'value' nests arrays and objects more than 100 deep",
        "field": "value",
    }
    assert (await caller.ok("memory.get", {**caller.ident, "memory_key": "past"}))["found"] is False
    over_mcp = await caller.tool(
        "loom_memory_set", {**caller.ident, "memory_key": "past", "value": _arrays(101)}
    )
    assert over_mcp["isError"] is True
    assert over_mcp["structuredContent"]["code"] == "VALIDATION_FAILED"
    assert over_mcp["structuredContent"]["field"] == "value"

    await caller.ok("memory.set", {**caller.ident, "memory_key": "at", "value": _arrays(100)})
    read = await caller.ok("memory.get", {**caller.ident, "memory_key": "at"})
    assert read["value"] == _arrays(100) and "degraded" not in read


@pytest.mark.parametrize("depth", [300, 5_000])
async def test_a_stored_value_too_deep_for_an_answer_is_read_cut_deleted_and_erased(
    caller: _Caller, ch_client: Any, depth: int
) -> None:
    """Fails when a read that carries such a row's value does not serve it cut with the
    note, at either depth, or when the row is not deleted and erased as any other."""
    if (await caller.health()).get("storage_authority") == "postgres":
        pytest.skip("the row is planted in ClickHouse, which serves it under that authority")
    user = f"user-{uuid.uuid4().hex[:8]}"
    scope = {**caller.ident, "user_id": user}
    written = await caller.ok("memory.set", {**scope, "memory_key": "deep", "value": ["shallow"]})
    _plant(ch_client, caller, "deep", _text(depth))

    got = await caller.ok("memory.get", {**scope, "memory_key": "deep"})
    by_id = await caller.ok(
        "memory.get_by_id", {"org": caller.org, "memory_id": written["memory_id"]}
    )
    listed = await caller.ok("memory.list", scope)
    bulk = await caller.ok("memory.bulk_get", {**scope, "memory_keys": ["deep"]})
    history = await caller.ok("memory.history", {**scope, "memory_key": "deep"})
    carrying = {
        "memory.get": got,
        "memory.get_by_id": by_id,
        "memory.bulk_get": bulk,
        "memory.history": history,
    }
    (entry,) = listed["entries"]
    if isinstance(entry["value"], str):
        # A list serves a preview: the first characters of a long text, which is no JSON.
        assert entry["value_truncated"] is True and "degraded" not in listed
    else:
        carrying["memory.list"] = listed
    for name, answer in carrying.items():
        assert _NOTE in answer.get("degraded", []), name
        assert _depth(answer) == _CUT_AT, name
    assert got["found"] is True and _depth(got["value"]) == _CUT_AT - 1
    assert ("memory.list" in carrying) == (depth == 300)
    over_mcp = await caller.tool("loom_memory_get", {**scope, "memory_key": "deep"})
    assert over_mcp["isError"] is False
    assert _NOTE in over_mcp["structuredContent"]["degraded"]

    # What a read kept of the value is deeper than a write accepts.
    back = await caller.post("memory.set", {**scope, "memory_key": "deep", "value": got["value"]})
    assert back.status_code == 422 and back.json()["detail"]["field"] == "value"

    deleted = await caller.ok("memory.delete", {**scope, "memory_key": "deep"})
    assert deleted["found"] is True and deleted["tombstoned"] is True
    assert (await caller.ok("memory.get", {**scope, "memory_key": "deep"}))["found"] is False

    erased = await caller.ok(
        "erasure.request",
        {
            "org": caller.org,
            "scope_type": "user_id",
            "scope_value": user,
            "requester": "ops@example.com",
            "urgency": "normal",
        },
    )
    assert erased["status"] == "completed", erased
    left = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {org:String} AND user_id = {user:String}",
        parameters={"org": caller.org, "user": user},
    )
    assert left.result_rows[0][0] == 0


async def test_a_restore_refuses_a_snapshot_holding_a_value_nested_past_the_bound(
    caller: _Caller, ch_client: Any
) -> None:
    """Fails when a restore stores a value `memory.set` refuses, or writes before it
    refuses: the snapshot at the bound restores and reads whole, the same snapshot one
    level deeper is refused naming the memory and leaves no row."""
    written = await caller.ok(
        "memory.set", {**caller.ident, "memory_key": "kept", "value": _arrays(100)}
    )
    snapshot = await caller.ok(
        "namespace.snapshot",
        {"org": caller.org, "namespace": caller.namespace, "include_audit_tail_n": 0},
    )
    (memory,) = [m for m in snapshot["memories"] if m["memory_key"] == "kept"]
    assert json.loads(memory["value"]) == _arrays(100)

    whole = f"{caller.namespace}-whole"
    await caller.ok(
        "namespace.restore", {"org": caller.org, "target_namespace": whole, "payload": snapshot}
    )
    read = await caller.ok("memory.get", {**caller.ident, "namespace": whole, "memory_key": "kept"})
    assert read["value"] == _arrays(100) and "degraded" not in read
    assert _rows(ch_client, caller.org, whole) >= 1  # the count below sees a restore's rows

    memory["value"] = _text(101)
    refused_into = f"{caller.namespace}-refused"
    refused = await caller.post(
        "namespace.restore",
        {"org": caller.org, "target_namespace": refused_into, "payload": snapshot},
    )
    assert refused.status_code == 422, refused.text[:500]
    assert refused.json()["detail"]["message"] == (
        f"memory {written['memory_id']} ('kept'): its value is nested deeper than Loom reads"
    )
    assert _rows(ch_client, caller.org, refused_into) == 0

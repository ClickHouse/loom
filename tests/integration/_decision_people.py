"""In-process steps of the decision people tests: the fleet past (or short of) the people
marks, a meeting whose turns state an owner, the evidence check's model scripted, a
decision's stored record and row tags, and the operations over HTTP, MCP and the Python
SDK's raw call in this process, with sign-in off.

Every call runs on the test's event loop with this process's ClickHouse client connected.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.llm.client import LLMResult
from server.memory.domain import decision_extract as dx
from tests.integration import _lineage

NS = "decisions"
AGENT = "claude-code"
# Ben's turn states Ana's commitment and the date; Ana's agrees.
OWNER_TURN = ("Ben Ode", "Ana Ruiz will own the export rollout, done by April 2.")
AGREES = ("Ana Ruiz", "Yes, I own the rollout.")
DECISION = {
    "agent": AGENT,
    "category": "release",
    "reasoning": "The export needs one person who signs off each step.",
    "outcome": "Ship the export behind a flag",
}


def scenario() -> str:
    """A scenario of its own, so each case records under a key of its own."""
    return f"Who runs the export rollout {uuid.uuid4().hex[:8]}"


def marks(monkeypatch: pytest.MonkeyPatch, *, on: bool = True) -> None:
    """Every live replica past every migration (`on`), or none read: this process sends no
    heartbeat, so the fleet read answers what the test sets."""
    from server.core import instances

    async def state(ch: Any, migration: int) -> bool | None:
        return True if on else None

    monkeypatch.setattr(instances, "fleet_state", state)
    instances._fleet.clear()


class EvidenceModel:
    """The model the evidence check calls, scripted: each evidence call answers the next
    reply, or raises it; every other call goes to the model this process chose."""

    def __init__(self, replies: Sequence[str | BaseException]) -> None:
        from server.llm.client import get_llm_client

        self.replies = list(replies)
        self.prompts: list[str] = []
        self._other = get_llm_client()

    async def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        response_format: dict[str, str] | None = None,
    ) -> LLMResult:
        if system != dx.EVIDENCE_SYSTEM:
            return await self._other.complete(
                system, user, max_tokens=max_tokens, response_format=response_format
            )
        self.prompts.append(user)
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return LLMResult(
            text=reply, tokens_in=1, tokens_out=1, provider="fake", model="fake-evidence"
        )


def evidence_model(monkeypatch: pytest.MonkeyPatch, *replies: str | BaseException) -> EvidenceModel:
    model = EvidenceModel(replies)
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: model)
    return model


def quotes(**fields: str) -> str:
    """An evidence reply quoting `fields` (field -> its words)."""
    return json.dumps({"fields": [{"field": f, "quote": q} for f, q in fields.items()]})


async def meeting(org: str, said: Sequence[tuple[str, str]] = (OWNER_TURN, AGREES)) -> str:
    """A meeting of `said` (speaker, words), its first turn at 12:34; its address."""
    return await _lineage.add_meeting(org, NS, said=said)


async def stored(org: str, key: str) -> dict[str, Any]:
    """The active decision record at `key`, as stored."""
    from server.memory.store import active_record

    rec = await active_record(org, NS, "decision", key, ch=get_client())
    assert rec is not None, key
    out: dict[str, Any] = json.loads(rec.record_json)
    return out


async def tags(org: str, key: str, agent: str = AGENT) -> list[str]:
    """The tags of `agent`'s memory row at `key`, as stored."""
    await _lineage.projected(org, NS)
    row = await get_client().query_one(
        "SELECT tags FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND agent = {agent:String} AND memory_key = {key:String}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": org, "ns": NS, "agent": agent, "key": key},
    )
    assert row is not None, key
    return [str(t) for t in row["tags"]]


@contextlib.asynccontextmanager
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations, gates and handlers over HTTP and MCP in this process, with
    sign-in off, as a client of the app: the server's application, which binds the session
    protection each request declares (`_session_protection`)."""
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", False)
    app = HTTPApplication()
    http_transport.attach(app)
    mcp_transport.attach(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as c:
        yield c


async def over_http(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    out: dict[str, Any] = r.json()
    return out


async def over_mcp(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The structured result of a `tools/call` of `loom_op` for `op`."""
    call = {"name": "loom_op", "arguments": {"op": op, "arguments": body}}
    r = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    )
    assert r.status_code == 200, r.text[:400]
    result: dict[str, Any] = r.json()["result"]
    assert result.get("isError") is not True, result
    out: dict[str, Any] = result["structuredContent"]
    return out


async def over_sdk(client: httpx.AsyncClient, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """The Python SDK's raw call of `op`, sent to the app `client` serves."""
    from loom.transport import Transport

    sdk = Transport("http://test")
    sdk._client._transport = client._transport
    try:
        return await sdk.post(f"/v1/{op}", body)
    finally:
        await sdk.close()

"""Client-posted turns name their prompt and join Loom's calls of that prompt, against a
running server.

A client posts its model turns with `cost.record_turns`, each naming the prompt it answered;
its Loom calls of that prompt declare the same id (`X-Loom-Prompt-Id`). `cost.agent_summary`
grouped by `prompt_id` counts the client's turns per prompt and `cost.summary` grouped by
`prompt_id` its Loom calls, so one key joins the two. The reach case runs the handler in
this process, under a bound token, over the server's ClickHouse.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import context
from server.auth.jwt import AuthInfo
from server.core import ch as ch_module
from server.core.ch import CHClient
from server.insights.api.models_cost import CostAgentSummaryInput
from server.insights.app import cost as handlers
from server.operations.base import Role
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ORG = unique_org("turn-prompts")


def _window() -> tuple[date, date]:
    """Yesterday and today (UTC), so a row written just before midnight still reads."""
    today = datetime.now(UTC).date()
    return today - timedelta(days=1), today


def _turn(message_id: str, prompt_id: str, **counters: int) -> dict[str, Any]:
    return {
        "message_id": message_id,
        "model": "claude-opus-5-5",
        "input_tokens": 100,
        "output_tokens": 10,
        "prompt_id": prompt_id,
        **counters,
    }


class _Client:
    """Posts ops to the server as a writer of `namespace`, declaring a prompt id when
    asked."""

    def __init__(self, http: httpx.AsyncClient, token: str, namespace: str) -> None:
        self.http, self.token, self.namespace = http, token, namespace

    async def __call__(self, op: str, body: dict[str, Any], prompt_id: str = "") -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}
        if prompt_id:
            headers["X-Loom-Prompt-Id"] = prompt_id
        r = await self.http.post(
            f"/v1/{op}",
            json={"org": ORG, "namespace": self.namespace, "agent": "turns", **body},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        return r.json()

    async def record(self, session_id: str, *turns: dict[str, Any]) -> Any:
        return await self("cost.record_turns", {"session_id": session_id, "turns": list(turns)})

    async def by_prompt(self, op: str) -> dict[str, dict[str, Any]]:
        """`op`'s rows grouped by `prompt_id` over the window, by prompt."""
        start, end = _window()
        body = {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "group_by": ["prompt_id"],
            "agent": None,
        }
        return {r["prompt_id"]: r for r in (await self(op, body))["rows"]}


@pytest_asyncio.fixture
async def client(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[_Client]:
    ns = f"turns-{uuid.uuid4().hex[:8]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="turns")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as http:
        yield _Client(http, token, ns)


async def _grouped(
    client: _Client, op: str, want: dict[str, int], field: str
) -> dict[str, dict[str, Any]]:
    """`op` by prompt once each prompt in `want` has its `field` count."""

    async def rows() -> dict[str, dict[str, Any]] | None:
        got = await client.by_prompt(op)
        return got if all(got.get(p, {}).get(field) == n for p, n in want.items()) else None

    return await eventually(rows, max_wait=10.0, description=f"{op} by prompt: {want}")


@pytest.mark.asyncio
async def test_a_prompts_turns_and_loom_calls_join_on_its_id(client: _Client) -> None:
    p1, p2 = f"p1-{uuid.uuid4().hex}", f"p2-{uuid.uuid4().hex}"
    out = await client.record(
        f"s-{uuid.uuid4().hex[:8]}",
        _turn("m1", p1, reasoning_tokens=4),
        _turn("m2", p1),
        _turn("m3", p2),
    )
    assert (out["recorded"], out["reasoning_dropped"]) == (3, 0)
    await client("memory.set", {"memory_key": "facts/export", "value": "the export job runs"})
    for _ in range(2):
        await client("memory.get", {"memory_key": "facts/export"}, prompt_id=p1)

    turns = await _grouped(client, "cost.agent_summary", {p1: 2, p2: 1}, "turns")
    assert set(turns) == {p1, p2}
    assert (turns[p1]["reasoning_tokens"], turns[p1]["output_tokens"]) == (4, 20)
    calls = await _grouped(client, "cost.summary", {p1: 2}, "calls")
    assert p2 not in calls


@pytest.mark.asyncio
async def test_a_turn_posted_again_reads_its_newer_prompt(client: _Client, ch_client: Any) -> None:
    session = f"s-{uuid.uuid4().hex[:8]}"
    first, second = f"pa-{uuid.uuid4().hex}", f"pb-{uuid.uuid4().hex}"
    await client.record(session, _turn("m1", first))
    # Two posts in one async flush could share a version; the store orders them apart.
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    await client.record(session, _turn("m1", second))
    turns = await _grouped(client, "cost.agent_summary", {second: 1}, "turns")
    assert first not in turns


@pytest.mark.asyncio
async def test_reasoning_above_the_output_is_stored_as_zero(client: _Client) -> None:
    prompt = f"p-{uuid.uuid4().hex}"
    out = await client.record(
        f"s-{uuid.uuid4().hex[:8]}",
        _turn("m1", prompt, reasoning_tokens=11),
        _turn("m2", prompt, reasoning_tokens=10),
        _turn("m3", "not an id"),
    )
    assert (out["recorded"], out["reasoning_dropped"]) == (3, 1)
    turns = await _grouped(client, "cost.agent_summary", {prompt: 2, "": 1}, "turns")
    assert (turns[prompt]["reasoning_tokens"], turns[prompt]["output_tokens"]) == (10, 20)


@pytest_asyncio.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    ch = CHClient()
    await ch.connect()
    monkeypatch.setattr(handlers, "get_client", lambda: ch)
    # The org-wide scope reads the caller's grants through the shared client.
    monkeypatch.setattr(ch_module, "get_client", lambda: ch)
    try:
        yield ch
    finally:
        await ch.disconnect()


@pytest.mark.asyncio
async def test_an_org_wide_summary_counts_only_the_turns_in_reach(
    store: CHClient,
    monkeypatch: pytest.MonkeyPatch,
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    prompt = f"p-{uuid.uuid4().hex}"
    a, b = f"reach-a-{uuid.uuid4().hex[:6]}", f"reach-b-{uuid.uuid4().hex[:6]}"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as http:
        for ns, n in ((a, 1), (b, 2)):
            token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="turns")
            writer = _Client(http, token, ns)
            await writer.record("s-1", *(_turn(f"m{i}", prompt) for i in range(n)))
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
    stored = ch_client.query(
        "SELECT namespace, count() FROM loom.agent_turn_usage FINAL "
        "WHERE org = {org:String} AND prompt_id = {p:String} GROUP BY namespace",
        parameters={"org": ORG, "p": prompt},
    ).result_rows
    assert dict(stored) == {a: 1, b: 2}
    viewer = AuthInfo(
        subject="viewer",
        org=ORG,
        namespaces=(a,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        ns_roles=((a, "viewer"),),
    )
    monkeypatch.setattr(context, "current_auth", lambda: viewer)
    start, end = _window()
    inp = CostAgentSummaryInput(org=ORG, from_date=start, to_date=end, group_by=["prompt_id"])

    rows = {r.prompt_id: r for r in (await handlers.handle_cost_agent_summary(inp)).rows}
    assert rows[prompt].turns == 1

"""`RunClient.active` sends the agent's org, namespace and limit, and each filter only
when the caller sets it, in the async and the blocking form."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent, SyncAgent

ANSWER = {"runs": [], "truncated": False, "namespaces_read": ["n"], "generated_at": ""}


def _sent(**kwargs: Any) -> dict[str, Any]:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[dict[str, Any]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        assert op_path == "/v1/run.active"
        sent.append(payload)
        return ANSWER

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        assert asyncio.run(agent.run.active(**kwargs)) == ANSWER
    finally:
        asyncio.run(agent.close())
    return sent[0]


def test_a_bare_call_sends_no_filter() -> None:
    assert _sent() == {"org": "o", "namespace": "n", "limit": 100}


def test_each_filter_set_reaches_the_request() -> None:
    payload = _sent(
        namespaces=("team",),
        repos=["acme/api"],
        states=["stuck", "waiting_on_person"],
        mine=True,
        actors=["human:ben@x.io"],
        clients=["codex"],
        task_id="T-1",
        closed_within_seconds=3600,
        stuck_idle_seconds=900,
        limit=20,
    )
    assert payload == {
        "org": "o",
        "namespace": "n",
        "limit": 20,
        "namespaces": ["team"],
        "repos": ["acme/api"],
        "states": ["stuck", "waiting_on_person"],
        "mine": True,
        "actors": ["human:ben@x.io"],
        "clients": ["codex"],
        "task_id": "T-1",
        "closed_within_seconds": 3600,
        "stuck_idle_seconds": 900,
    }


def test_the_blocking_agent_sends_the_same_request() -> None:
    agent = SyncAgent(org="o", namespace="n", agent="a", api_key="k")
    sent: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return ANSWER

    agent._agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        assert agent.run.active(mine=True) == ANSWER
    finally:
        agent.close()
    assert sent == [("/v1/run.active", {"org": "o", "namespace": "n", "limit": 100, "mine": True})]

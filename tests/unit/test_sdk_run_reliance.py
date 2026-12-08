"""`Agent.run.reliance` posts the run to `run.reliance` under the agent's org and
namespace and returns the answer as the server sent it."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent


def test_reliance_posts_the_run_to_its_op() -> None:
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []
    answer = {"found": True, "items": [], "truncated": False}

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        out = asyncio.run(agent.run.reliance("r1"))
    finally:
        asyncio.run(agent.close())

    assert sent == [("/v1/run.reliance", {"org": "o", "namespace": "n", "run_id": "r1"})]
    assert out is answer

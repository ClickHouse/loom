"""`Agent.run.reliance` posts the run to `run.reliance` under the agent's org and
namespace and returns the answer as the server sent it. It sends `namespaces` only when
the caller names some."""

from __future__ import annotations

import asyncio
from typing import Any

from loom import Agent


def _sent(*args: Any, **kwargs: Any) -> tuple[list[tuple[str, dict[str, Any]]], Any, Any]:
    """What `agent.run.reliance(*args, **kwargs)` posts, its answer and the server's."""
    agent = Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")
    sent: list[tuple[str, dict[str, Any]]] = []
    answer = {"found": True, "items": [], "truncated": False}

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return answer

    agent.transport.post = fake_post  # type: ignore[method-assign]
    try:
        out = asyncio.run(agent.run.reliance(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent, out, answer


def test_reliance_posts_the_run_to_its_op() -> None:
    sent, out, answer = _sent("r1")

    assert sent == [("/v1/run.reliance", {"org": "o", "namespace": "n", "run_id": "r1"})]
    assert out is answer


def test_reliance_sends_the_named_namespaces() -> None:
    sent, _, _ = _sent("r1", namespaces=("team-kb", "@me"))

    assert sent == [
        (
            "/v1/run.reliance",
            {"org": "o", "namespace": "n", "run_id": "r1", "namespaces": ["team-kb", "@me"]},
        )
    ]
    # No name is no field: a server that does not know it is sent today's body.
    for nothing in (None, [], ()):
        [(_, body)] = _sent("r1", namespaces=nothing)[0]
        assert "namespaces" not in body

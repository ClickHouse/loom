"""`Agent.live.query` posts the calls, or a handle's page, to `live.query` under the
identity `agent.call` sends and returns the answer as the server sent it: the same rows and
receipt digest `loom_query`, HTTP, `loom call` and `loom live query` read."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent, SyncAgent

ADDRESS = "team/events/count_by_service"
# What the Agent below stamps on each call: its org, namespace and agent, "-" for the rest.
IDENTITY = {
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "run_id": "-",
}
CALL = {"op": ADDRESS, "params": {"service": "api", "since": "2026-01-01T00:00:00Z"}}
ANSWER = {
    "request_id": "req_1",
    "calls": [
        {
            "id": "c0",
            "op": ADDRESS,
            "status": "ok",
            "columns": [["service", "String"], ["n", "UInt64"]],
            "rows": [["api", 3]],
            "row_count": 1,
            "receipt": {"digest": "sha256:" + "a" * 64},
        }
    ],
}


def _recorded(agent: Agent) -> list[tuple[str, dict[str, Any]]]:
    """What `agent` posts from now on, each post answered `ANSWER`."""
    sent: list[tuple[str, dict[str, Any]]] = []

    async def fake_post(op_path, payload, idempotency_key=None, *, timeout_s=None):
        sent.append((op_path, payload))
        return ANSWER

    agent.transport.post = fake_post  # type: ignore[method-assign]
    return sent


def _agent() -> Agent:
    return Agent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x")


def _sent(*args: Any, **kwargs: Any) -> tuple[list[tuple[str, dict[str, Any]]], Any]:
    agent = _agent()
    sent = _recorded(agent)
    try:
        out = asyncio.run(agent.live.query(*args, **kwargs))
    finally:
        asyncio.run(agent.close())
    return sent, out


def test_calls_are_sent_under_the_agents_identity_and_the_answer_is_returned_unchanged() -> None:
    """Fails when the client reshapes the answer, drops a call field or sends a field the
    caller did not set."""
    sent, out = _sent([CALL], deadline_ms=5_000, max_age_s=0, reply_chars=8_000)
    assert sent == [
        (
            "/v1/live.query",
            {
                **IDENTITY,
                "calls": [CALL],
                "deadline_ms": 5_000,
                "max_age_s": 0,
                "reply_chars": 8_000,
            },
        )
    ]
    assert out is ANSWER


def test_the_body_names_the_agent_as_agent_call_sends_it() -> None:
    """Fails when `agent.live.query` leaves out the agent, user or session `agent.call`
    sends: the server would file the call's ledger row under no agent, out of every read
    of this agent's usage."""

    async def both() -> list[tuple[str, dict[str, Any]]]:
        agent = _agent()
        sent = _recorded(agent)
        try:
            await agent.live.query([CALL])
            await agent.call("live.query", {"calls": [CALL]})
        finally:
            await agent.close()
        return sent

    by_method, by_call = asyncio.run(both())
    assert by_method == by_call
    assert by_method[1]["agent"] == "a"


def test_format_fills_each_call_that_sets_none() -> None:
    """Fails when `format` overrides a call's own, or misses a call that sets none."""
    own = {**CALL, "id": "csv", "format": "csv"}
    sent, _ = _sent([CALL, own], format="table", handle_ttl_s=600)
    assert sent[0][1] == {
        **IDENTITY,
        "calls": [{**CALL, "format": "table"}, own],
        "handle_ttl_s": 600,
    }
    assert "format" not in CALL


def test_a_handle_is_paged_with_the_page_fields_alone() -> None:
    """Fails when a page read sends calls, or leaves out its offset, limit or format."""
    sent, _ = _sent(handle="h_1", offset=100, limit=50, format="objects")
    assert sent[0][1] == {
        **IDENTITY,
        "handle": "h_1",
        "offset": 100,
        "limit": 50,
        "format": "objects",
    }
    reduce = {"group_by": ["service"], "aggregates": [{"fn": "count"}]}
    sent, _ = _sent(handle="h_1", reduce=reduce)
    assert sent[0][1] == {**IDENTITY, "handle": "h_1", "reduce": reduce}


@pytest.mark.parametrize(
    ("args", "kwargs"), [((), {}), (([CALL],), {"handle": "h_1"})], ids=["neither", "both"]
)
def test_calls_and_handle_go_one_at_a_time(args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="pass calls or handle"):
        _sent(*args, **kwargs)


def test_the_blocking_agent_sends_the_calls_and_returns_the_answer() -> None:
    """Fails when the blocking client drops an argument or reshapes the answer."""
    with SyncAgent(org="o", namespace="n", agent="a", api_key="k", base_url="http://x") as sync:
        sent = _recorded(sync._agent)
        out = sync.live.query(calls=[CALL], format="table")
    assert sent == [("/v1/live.query", {**IDENTITY, "calls": [{**CALL, "format": "table"}]})]
    assert out == ANSWER

"""The Python SDK gives an op the attempt timeout the server declares for it
(`Operation.client_timeout_s`) while its caller set none, as the TypeScript SDK does."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from loom import Agent
from loom.erasure import ErasureClient
from loom.ops import OPS

from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S
from server.operations.registry import ALL_OPERATIONS


def _read_timeouts(agent: Agent, send: Callable[[Agent], Awaitable[Any]]) -> list[float]:
    """The read timeout each request `send` makes went out with."""
    seen: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        return httpx.Response(200, json={})

    async def go() -> None:
        agent.transport._client._transport = httpx.MockTransport(handler)
        await send(agent)
        await agent.close()

    asyncio.run(go())
    return seen


def _calls(*calls: tuple[str, float | None]) -> Callable[[Agent], Awaitable[None]]:
    async def send(agent: Agent) -> None:
        for op, timeout_s in calls:
            await agent.call(op, _BODIES[op], timeout_s=timeout_s)

    return send


_BODIES = {"memory.redact": {"memory_id": "m", "version": 1}, "memory.get": {"memory_key": "k"}}


def _agent(**kw: Any) -> Agent:
    return Agent(
        "acme", "support", "assistant", base_url="http://x", api_key="k", auto_run=False, **kw
    )


def test_an_op_that_declares_a_timeout_gets_it_while_the_caller_set_none() -> None:
    sent = _read_timeouts(_agent(), _calls(("memory.redact", None), ("memory.get", None)))
    assert sent == [PUBLISHER_WAIT_TIMEOUT_S, 60]


def test_a_timeout_the_caller_set_applies_to_every_op() -> None:
    sent = _read_timeouts(
        _agent(timeout_s=45), _calls(("memory.redact", None), ("memory.get", None))
    )
    assert sent == [45, 45]
    assert _read_timeouts(_agent(), _calls(("memory.redact", 7.0))) == [7]


def test_an_erasure_request_takes_the_declared_or_the_callers_timeout() -> None:
    def erase(agent: Agent) -> Awaitable[Any]:
        return ErasureClient(agent).request(scope_type="user_id", scope_value="u", requester="r")

    assert _read_timeouts(_agent(), erase) == [PUBLISHER_WAIT_TIMEOUT_S]
    assert _read_timeouts(_agent(timeout_s=90), erase) == [90]


def test_the_op_table_carries_every_declared_timeout() -> None:
    declared = {op.name: op.client_timeout_s for op in ALL_OPERATIONS if op.client_timeout_s}
    assert declared
    assert {name: s.client_timeout_s for name, s in OPS.items() if s.client_timeout_s} == declared

"""The SDK adapters' write of a framework's text: one refused because the agent's run read
nothing in Loom and it declares nothing goes once more with `labels=[]`, and any other
refusal raises with nothing more sent."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.errors import LoomError, from_response
from loom.integrations._outside import awrite_from_outside, write_from_outside

UNDECLARED = {
    "code": "VALIDATION_FAILED",
    "message": "Declare what the write came from.",
    "reason": "derivation_required",
    "namespaces": [],
}


def _refusing(error: LoomError) -> tuple[list[dict[str, Any]], Any]:
    """A send refused with `error` while it declares no `labels`, and stored once it does:
    the keyword arguments of each send."""
    sent: list[dict[str, Any]] = []

    def send(key: str, **kw: Any) -> dict[str, Any]:
        sent.append({"key": key, **kw})
        if "labels" not in kw:
            raise error
        return {"version": 1}

    return sent, send


def test_a_write_refused_for_declaring_nothing_goes_once_more_declaring_outside_content() -> None:
    sent, send = _refusing(from_response({"detail": UNDECLARED}, 422))
    assert write_from_outside(send, "seat", tags=["travel"]) == {"version": 1}
    assert sent == [
        {"key": "seat", "tags": ["travel"]},
        {"key": "seat", "tags": ["travel"], "labels": []},
    ]


@pytest.mark.parametrize(
    "error",
    [
        from_response({"detail": {**UNDECLARED, "namespaces": ["r1"]}}, 422),
        from_response({"detail": {**UNDECLARED, "setting": "label_person_writes"}}, 422),
        from_response({"detail": {**UNDECLARED, "reason": "label_shadow"}}, 422),
        from_response(
            {"detail": {"code": "BACKEND_UNAVAILABLE", "reason": "derivation_pending"}}, 503
        ),
    ],
    ids=["names-what-was-read", "names-a-setting", "another-reason", "not-a-validation-error"],
)
def test_any_other_refusal_raises_and_sends_nothing_more(error: LoomError) -> None:
    """A refusal that names the namespaces the run read, or the setting it rests on, is not
    answered by declaring the text from outside Loom."""
    sent, send = _refusing(error)
    with pytest.raises(type(error)):
        write_from_outside(send, "seat")
    assert sent == [{"key": "seat"}]


def test_the_async_write_resends_through_a_real_agent_and_reads_the_labelled_answer() -> None:
    """Fails when the SDK raises the 422 as anything but a ValidationError carrying its
    detail, or when it refuses the answer of a write that sent `labels`."""
    bodies: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "labels" not in body:
            return httpx.Response(422, json={"detail": UNDECLARED})
        stored = {"memory_key": "seat", "memory_id": "m1", "version": 1, "label_checked": True}
        return httpx.Response(200, json=stored)

    async def run() -> Any:
        agent = Agent(
            org="acme",
            namespace="support",
            agent="bot",
            base_url="http://inert.invalid",
            api_key="test-token",
            pacing=False,
            mentor_brief=False,
            auto_run=False,
        )
        agent.transport._client._transport = httpx.MockTransport(respond)
        try:
            return await awrite_from_outside(agent.memory.set, "seat", "Prefers an aisle seat")
        finally:
            await agent.transport.close()

    assert asyncio.run(run())["memory_id"] == "m1"
    assert "labels" not in bodies[0] and bodies[1]["labels"] == []
    assert bodies[1]["value"] == "Prefers an aisle seat"

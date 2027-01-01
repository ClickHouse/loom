"""A stored answer (`Idempotency-Key` over HTTP, `_idempotency_key` over MCP) of a call
that names a person as its audience is kept for the audience it was answered for: the
audience as sent, the person it resolves to and whether it narrows the read.

A call sent again with its key, body and audience is answered from the stored answer while
the audience resolves to the same person. Once it resolves to another, the call is refused
409 `IDEMPOTENT_CONFLICT`: no handler runs and the stored answer stays as it is."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.bearer as bearer_mod
import server.core.idempotency as idempotency
import server.transport.mcp_call as mcp_call
from server.auth import aliases, reach
from server.auth.jwt import AuthInfo, TokenError
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.identity.domain import read_scope
from server.operations.base import Operation, Role
from tests.unit.nesting_transports import Transports, probe, tool, wire
from tests.unit.principals import principal

ORG, NS = "org-a", "a"
_AUDIENCE = "user:one@made-up.example"
_ARGUMENTS = {"org": ORG, "namespace": NS, "agent": "-", "text": "t", "audience": _AUDIENCE}
# The person `u1`'s own token, which the bearer `u1` verifies as.
_U1 = principal(
    Role.VIEWER, org=ORG, namespaces=(NS,), subject="u1", service_account=False, token_id="t1"
)


class _In(AudienceInput):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(AudienceEcho):
    text: str


@dataclass
class _Sends:
    """Both transports around one probe write that answers content, the person each run
    of its handler was answered for, and the login handle the audience's address is tied
    to."""

    wired: Transports
    op: Operation
    ran: list[str]
    tied_to: dict[str, str]

    def send(self, transport: str) -> tuple[str, str]:
        """One call of `u1` under the key `k`, with one body and audience: whether its
        handler `ran`, a stored answer was served (`replay`) or the key was refused
        (`conflict`), and the audience the answer echoes."""
        if transport == "http":
            headers = {"Authorization": "Bearer u1", "Idempotency-Key": "k"}
            answer = self.wired.http.post(f"/v1/{self.op.name}", json=_ARGUMENTS, headers=headers)
            if answer.status_code == 409:
                refusal = answer.json()["detail"]
                assert refusal["code"] == "IDEMPOTENT_CONFLICT", refusal
                assert refusal["message"] == idempotency.CONFLICT_MESSAGE
                assert "X-Idempotent-Replay" not in answer.headers
                return "conflict", ""
            assert answer.status_code == 200, answer.text
            replayed = answer.headers.get("X-Idempotent-Replay") == "true"
            return "replay" if replayed else "ran", answer.json()["audience"]
        params = {"name": tool(self.op), "arguments": {**_ARGUMENTS, "_idempotency_key": "k"}}
        result = asyncio.run(mcp_call._call_tool(1, params, auth=_U1))["result"]
        if result["isError"]:
            refusal = result["structuredContent"]
            assert refusal["code"] == "IDEMPOTENT_CONFLICT", result
            assert refusal["error"] == idempotency.CONFLICT_MESSAGE
            assert "idempotentReplay" not in result.get("_meta", {})
            return "conflict", ""
        replayed = result.get("_meta", {}).get("idempotentReplay") is True
        return "replay" if replayed else "ran", result["structuredContent"]["audience"]


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> _Sends:
    """The probe behind the real router, the real MCP tool call, the real audience and
    read scope gates and the real idempotency decision, over a store stand-in keyed as the
    decision keys it. The bearer `u1` verifies as `u1`'s token, the address of the audience
    is tied to `u1`, every live process narrows a read by its audience, no bot has a daily
    cost bound and the probe may be served under an audience that narrows the read."""
    ran: list[str] = []
    tied_to = {"handle": "u1"}

    async def _run(inp: _In) -> _Out:
        bound = reach.current()
        ran.append(bound.audience.wire() if bound is not None else "")
        return _Out(text=inp.text)

    def _verify(bearer: str) -> AuthInfo:
        if bearer != "u1":
            raise TokenError("bad token")
        return _U1

    async def _owner(org: str, subject: str, **_: Any) -> str | None:
        return tied_to["handle"] if (org, subject) == (ORG, "one@made-up.example") else None

    async def _no_bound(*_a: Any, **_k: Any) -> None:
        return None

    op = probe("test.answer_by_audience", _In, _Out, _run)
    wired = wire(monkeypatch, [op])
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(aliases, "verified_owner", _owner)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr("server.transport.gates.bot_cost", _no_bound)
    monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, op.name, "a probe: it reads no memory")
    return _Sends(wired, op, ran, tied_to)


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_call_sent_again_with_its_key_for_a_person_audience_that_resolves_to_another_person_is_refused(
    sends: _Sends, transport: str
) -> None:
    """A keyed call under a person audience is answered for the person the audience
    resolves to. Sent again with the same key, body and audience once the audience
    resolves to another person, it is refused 409 `IDEMPOTENT_CONFLICT` and carries no
    replay mark: its handler ran once, for the first person, and the store holds the first
    answer as it was."""
    assert sends.send(transport) == ("ran", _AUDIENCE)
    kept = dict(sends.wired.stored)
    assert list(kept.values()) == [{"audience": _AUDIENCE, "text": "t"}]

    sends.tied_to["handle"] = "u2"
    assert sends.send(transport) == ("conflict", "")
    assert sends.ran == ["user:u1"]
    assert sends.wired.stored == kept


def test_a_call_sent_again_with_its_key_for_the_audience_it_was_answered_for_is_replayed(
    sends: _Sends,
) -> None:
    """A keyed call under a person audience, sent again with the same key, body and
    audience while the audience resolves to the same person, is answered from the stored
    answer: its handler ran once."""
    assert sends.send("http") == ("ran", _AUDIENCE)
    assert sends.send("http") == ("replay", _AUDIENCE)
    assert sends.ran == ["user:u1"]

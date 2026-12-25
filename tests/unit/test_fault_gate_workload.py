"""The fault gate's client (scripts/gates/testsupport/fault_gate/workload.py): the token
each request carries, and what an answer says when none came."""

from __future__ import annotations

import time

import httpx
import pytest

from scripts.gates.testsupport.fault_gate.workload import Answer, Client, Tokens


def test_the_first_request_gets_a_token_on_a_host_booted_minutes_ago(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The monotonic clock counts from boot: on a fresh runner it is below the renewal
    age, and a key with no token yet is still minted, not answered empty."""
    monkeypatch.setattr(time, "monotonic", lambda: 30.0)
    tokens = Tokens()
    token = tokens.get("fg-a", admin=True)
    assert token.count(".") == 2
    assert tokens.get("fg-a", admin=True) == token
    assert tokens.get("fg-a") not in ("", token)


async def test_an_answer_that_never_came_names_the_client_exception() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = Client(Tokens())
    client.http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    answer = await client.call("http://cell", "memory.set", {}, org="fg-a")
    await client.close()
    assert answer.unknown
    assert str(answer) == "0 CONNECTION (ConnectError: refused)"
    assert str(Answer(503, None, "BACKEND_UNAVAILABLE")) == "503 BACKEND_UNAVAILABLE"

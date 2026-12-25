"""The fault gate's client (scripts/gates/testsupport/fault_gate/workload.py): the token
each request carries, and what an answer says when none came."""

from __future__ import annotations

import time

import pytest

from scripts.gates.testsupport.fault_gate.workload import Answer, Tokens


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


def test_an_answer_that_never_came_names_the_client_exception() -> None:
    assert str(Answer(503, None, "BACKEND_UNAVAILABLE")) == "503 BACKEND_UNAVAILABLE"
    lost = Answer(0, None, "CONNECTION", error="ReadError: reset")
    assert str(lost) == "0 CONNECTION (ReadError: reset)"

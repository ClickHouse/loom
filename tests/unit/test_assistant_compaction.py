"""`assistant_provider_compaction` lets the anthropic provider clear old tool results from
its context; every other route sends its requests as they are. Citations still verify
against Loom's own receipts, and a repeat carries the result it repeats, which the model
may no longer see (docs/architecture/assistant.md#provider-side-clearing)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.llm import agent as model
from server.llm import agent_bedrock, agent_http
from server.llm.customer import Customer
from server.settings import settings
from tests.unit._assistant_script import Turn, run_answer

MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "question"}]
BETA = "context-management-2025-06-27"
SEARCH = "loom_memory_search"
FREEZE = {"memory_key": "policy/deploy/freeze", "version": 12, "value": "Fridays"}


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def customer() -> Customer:
        return Customer()

    async def bearer(key: str, url: str) -> str:
        return "fixture-key"

    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    monkeypatch.setattr(agent_bedrock.customer, "require", customer)
    monkeypatch.setattr(type(settings), "gateway_required", lambda _: False)


def _request(provider: str, *, clear: bool) -> tuple[dict[str, str], dict[str, Any]]:
    """The headers and body of one turn's request on `provider`'s HTTP route."""
    turn = model.Turn(clear_tool_results=clear)

    async def built() -> tuple[dict[str, str], dict[str, Any]]:
        _, headers, body, _ = await agent_http.HTTPAgentModel(provider, "m")._request(
            MESSAGES, [], 100, turn
        )
        return headers, body

    return asyncio.run(built())


class _Signed(Exception):
    """Stops a Converse request once it is built."""


def _converse(monkeypatch: pytest.MonkeyPatch, *, clear: bool) -> dict[str, Any]:
    """The Converse payload of one bedrock turn, captured before it is signed."""
    payloads: list[dict[str, Any]] = []

    async def signed(payload: dict[str, Any], headers: dict[str, str]) -> Any:
        payloads.append(payload)
        raise _Signed

    monkeypatch.setattr(agent_bedrock, "_signed_request", signed)

    async def sent() -> None:
        stream = agent_bedrock.BedrockAgentModel("bedrock:fixture-profile").stream(
            MESSAGES, [], 100, model.Turn(clear_tool_results=clear)
        )
        with pytest.raises(_Signed):
            await anext(stream)

    asyncio.run(sent())
    (payload,) = payloads
    return payload


def test_clearing_is_off_by_default() -> None:
    assert settings.assistant_provider_compaction is False
    headers, body = _request("anthropic", clear=False)
    assert "context_management" not in body and "anthropic-beta" not in headers


def _clearing(trigger: int) -> dict[str, Any]:
    trigger_at = {"type": "input_tokens", "value": trigger}
    return {"edits": [{"type": "clear_tool_uses_20250919", "trigger": trigger_at}]}


def test_the_anthropic_route_asks_the_provider_to_clear_old_tool_results() -> None:
    headers, body = _request("anthropic", clear=True)
    # An eighth of the default 100,000-byte context bound: the provider's own default
    # trigger lies past every request that bound admits.
    assert body["context_management"] == _clearing(12_500)
    assert headers["anthropic-beta"] == BETA


def test_clearing_starts_at_an_eighth_of_the_context_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "assistant_max_context_bytes", 400_000)
    _, body = _request("anthropic", clear=True)
    assert body["context_management"] == _clearing(50_000)


@pytest.mark.parametrize("provider", ["openai", "local"])
def test_every_other_http_route_sends_its_request_as_it_is(provider: str) -> None:
    assert _request(provider, clear=True) == _request(provider, clear=False)


def test_the_bedrock_route_sends_its_request_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    on, off = _converse(monkeypatch, clear=True), _converse(monkeypatch, clear=False)
    assert on == off and "context_management" not in on


def _cited(monkeypatch: pytest.MonkeyPatch, *, clearing: bool) -> Any:
    """Four turns on the anthropic route: a search that finds the freeze policy, another,
    the first again, then an answer citing what the first found."""

    def answer(_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [FREEZE] if arguments["query"].casefold() == "freeze" else []}

    return run_answer(
        monkeypatch,
        "hi",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            Turn(calls=[(SEARCH, {"query": "rollback"})]),
            Turn(calls=[(SEARCH, {"query": "Freeze"})]),
            "Deploys freeze on Fridays [memory:policy/deploy/freeze@v12].",
        ],
        tools_answer=answer,
        assistant_provider="anthropic",
        assistant_model="claude-haiku-4-5",
        assistant_price_model="claude-haiku-4-5",
        assistant_answer_ceiling_usd=5.0,
        assistant_provider_compaction=clearing,
    )


def test_with_clearing_on_a_citation_still_verifies_against_loom_s_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, _ = _cited(monkeypatch, clearing=True)
    (cited,) = answer.citations
    assert cited.verified and answer.support == "supported"
    # The repeat carries what the call it repeats returned, unsent.
    repeat = answer.state.calls[-1]
    assert (repeat.outcome, repeat.receipt) == ("repeat", None)
    assert repeat.result == {"repeat_of": "call-1-0", "result": {"results": [FREEZE]}}


@pytest.mark.parametrize(("clearing", "provider"), [(False, "anthropic"), (True, "openai")])
def test_without_clearing_a_repeat_names_the_call_alone(
    monkeypatch: pytest.MonkeyPatch, clearing: bool, provider: str
) -> None:
    answer, _ = run_answer(
        monkeypatch,
        "hi",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            "Nothing stored in Loom answers this.",
        ],
        assistant_provider=provider,
        assistant_model="claude-haiku-4-5" if provider == "anthropic" else "gpt-4o-mini",
        assistant_price_model="claude-haiku-4-5" if provider == "anthropic" else "gpt-4o-mini",
        assistant_answer_ceiling_usd=5.0,
        assistant_provider_compaction=clearing,
    )
    assert answer.state.calls[-1].result == {"repeat_of": "call-1-0"}

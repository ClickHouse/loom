"""`assistant_thinking` asks a Claude model for adaptive thinking on the anthropic and
bedrock routes, and no request carries a `thinking` field while it is off or on another
route; a turn's reasoning blocks go back on the next request unchanged and in their
place, and never into the answer's text (docs/architecture/assistant.md#thinking)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from server.assistant.app import runtime
from server.core.errors import AssistantUpstreamError
from server.llm import agent as model
from server.llm import agent_bedrock, traits
from tests.unit._assistant_script import run_answer
from tests.unit.test_assistant_effort import (
    ABSTAIN,
    ANTHROPIC_TEXT,
    LOCAL_TEXT,
    MODELS,
    REDACTED,
    SENTINEL,
    THINKING,
    TOOL_USE,
    Wire,
    _answer,
    _anthropic,
    _reasoned_call,
    _responses,
    _stream,
)
from tests.unit.test_assistant_effort import offline as offline  # the fixture
from tests.unit.test_assistant_prompt_cache import _event

ADAPTIVE = {"type": "adaptive"}
BEDROCK_MODEL = "bedrock:explicit.profile"


def _shown(answer: runtime.Answer, events: list[Any]) -> str:
    """Everything of an answer its caller reads: its text and its events."""
    return "".join(answer.text) + json.dumps(events)


# ---- the anthropic route


@pytest.mark.parametrize("thinking", ["", "adaptive"])
def test_the_anthropic_route_asks_for_adaptive_thinking_only_when_it_is_set(
    monkeypatch: pytest.MonkeyPatch, thinking: str
) -> None:
    wire = Wire(_reasoned_call(redacted=False), ANTHROPIC_TEXT)
    _answer(monkeypatch, wire, assistant_thinking=thinking, assistant_reasoning_effort="medium")
    for body in wire.bodies:
        if thinking:
            assert body["thinking"] == ADAPTIVE
        else:
            assert "thinking" not in body
        # The effort goes as before, beside it.
        assert body["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize("redacted", [False, True])
def test_a_tool_turn_that_thought_goes_back_unchanged_and_outside_the_answer(
    monkeypatch: pytest.MonkeyPatch, redacted: bool
) -> None:
    wire = Wire(_reasoned_call(redacted=redacted), ANTHROPIC_TEXT)
    answer, events, _ = _answer(monkeypatch, wire, assistant_thinking="adaptive")
    _, second = wire.bodies
    blocks = [THINKING, *([REDACTED] if redacted else []), TOOL_USE]
    assert second["messages"][1] == {"role": "assistant", "content": blocks}
    # The signed block goes back byte for byte, and the answer is its text block alone.
    assert json.dumps(second["messages"][1]["content"][0]) == json.dumps(THINKING)
    assert "".join(answer.text) == ABSTAIN
    for reasoning in (SENTINEL, THINKING["signature"], REDACTED["data"]):
        assert reasoning not in _shown(answer, events)


def test_reasoning_between_two_calls_keeps_its_place(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each reasoning block goes back where it stood among the turn's tool calls."""
    second_use = {**TOOL_USE, "id": "toolu-2", "input": {"memory_key": "deploy/window"}}

    def call(use: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        delta = {"type": "input_json_delta", "partial_json": json.dumps(use["input"])}
        return {**use, "input": {}}, [delta]

    thought = (
        {"type": "thinking", "thinking": ""},
        [
            {"type": "thinking_delta", "thinking": THINKING["thinking"]},
            {"type": "signature_delta", "signature": THINKING["signature"]},
        ],
    )
    turn = _anthropic(thought, call(TOOL_USE), (REDACTED, []), call(second_use), stop="tool_use")
    wire = Wire(turn, ANTHROPIC_TEXT)
    answer, events, _ = _answer(monkeypatch, wire, assistant_thinking="adaptive")
    sent_back = wire.bodies[1]["messages"][1]["content"]
    assert sent_back == [THINKING, TOOL_USE, REDACTED, second_use]
    assert "".join(answer.text) == ABSTAIN and SENTINEL not in _shown(answer, events)


def test_a_model_that_refuses_thinking_is_sent_none_in_later_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = {
        "type": "invalid_request_error",
        "message": "thinking.type: Input tag 'adaptive' found using 'type' does not match "
        "any of the expected tags: 'disabled', 'enabled'",
    }
    wire = Wire(httpx.Response(400, json={"type": "error", "error": error}), ANTHROPIC_TEXT)
    _, events = _stream(monkeypatch, wire, assistant_thinking="adaptive")
    # Not sent again: the answer ends as the provider's refusal.
    assert len(wire.requests) == 1 and events[-1]["error"]["reason"] == "provider_refused"
    assert "thinking" in traits.traits(MODELS["anthropic"]).refused
    answer, _, _ = _answer(monkeypatch, wire, assistant_thinking="adaptive")
    assert "thinking" not in wire.bodies[1] and "".join(answer.text) == ABSTAIN


@pytest.mark.parametrize("route", ["openai", "local"])
def test_a_route_that_is_not_claude_ignores_the_setting(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    wire = Wire(_responses(reasoning=0) if route == "openai" else LOCAL_TEXT)
    answer, _, _ = _answer(monkeypatch, wire, route=route, assistant_thinking="adaptive")
    assert "thinking" not in json.dumps(wire.bodies[0]) and "".join(answer.text) == ABSTAIN


# ---- the bedrock route


def _converse(*frames: tuple[str, dict[str, Any]]) -> bytes:
    """One Converse turn of `frames` between its start and its usage."""
    usage = {"usage": {"inputTokens": 100, "outputTokens": 10}}
    events = [("messageStart", {"role": "assistant"}), *frames, ("metadata", usage)]
    return b"".join(_event(kind, data) for kind, data in events)


def _delta(index: int, delta: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return "contentBlockDelta", {"contentBlockIndex": index, "delta": delta}


def _stop(index: int) -> tuple[str, dict[str, Any]]:
    return "contentBlockStop", {"contentBlockIndex": index}


def _reasoned_converse(*, redacted: bool) -> bytes:
    """A Converse turn that reasons (in pieces, then signs), then calls a tool."""
    frames = [
        _delta(0, {"reasoningContent": {"text": "Weigh the freeze policy first. "}}),
        _delta(0, {"reasoningContent": {"text": SENTINEL}}),
        _delta(0, {"reasoningContent": {"signature": THINKING["signature"]}}),
        _stop(0),
    ]
    if redacted:
        frames += [_delta(1, {"reasoningContent": {"redactedContent": REDACTED["data"]}}), _stop(1)]
    index = 2 if redacted else 1
    start = {"toolUse": {"toolUseId": TOOL_USE["id"], "name": TOOL_USE["name"]}}
    frames += [
        ("contentBlockStart", {"contentBlockIndex": index, "start": start}),
        _delta(index, {"toolUse": {"input": json.dumps(TOOL_USE["input"])}}),
        _stop(index),
        ("messageStop", {"stopReason": "tool_use"}),
    ]
    return _converse(*frames)


CONVERSE_TEXT = _converse(
    _delta(0, {"text": ABSTAIN}), _stop(0), ("messageStop", {"stopReason": "end_turn"})
)


def _bedrock(
    monkeypatch: pytest.MonkeyPatch, wire: Wire, **overrides: Any
) -> tuple[runtime.Answer, list[Any]]:
    """A greeting answered on the bedrock route through `wire`, offline: the request is
    signed by no one, and the customer is the `offline` fixture's."""

    async def signed(
        payload: dict[str, Any], headers: dict[str, str]
    ) -> tuple[str, bytes, dict[str, str]]:
        body = json.dumps({k: v for k, v in payload.items() if k != "modelId"}).encode()
        return "https://bedrock.invalid/model/m/converse-stream", body, {}

    monkeypatch.setattr(agent_bedrock, "_signed_request", signed)
    monkeypatch.setattr(agent_bedrock, "refuse_off_gateway", lambda _url: None)
    monkeypatch.setattr(
        agent_bedrock,
        "get_model_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    return run_answer(
        monkeypatch,
        "hi",
        agent_model=agent_bedrock.BedrockAgentModel(BEDROCK_MODEL),
        assistant_provider="bedrock",
        assistant_model=BEDROCK_MODEL,
        assistant_price_model="claude-haiku-4-5",
        assistant_answer_ceiling_usd=5.0,
        bedrock_region="us-east-1",
        **overrides,
    )


@pytest.mark.parametrize("thinking", ["", "adaptive"])
def test_the_bedrock_route_asks_for_adaptive_thinking_only_when_it_is_set(
    monkeypatch: pytest.MonkeyPatch, thinking: str
) -> None:
    wire = Wire(_reasoned_converse(redacted=False), CONVERSE_TEXT)
    answer, _ = _bedrock(monkeypatch, wire, assistant_thinking=thinking)
    assert len(wire.bodies) == 2 and "".join(answer.text) == ABSTAIN
    for body in wire.bodies:
        if thinking:
            assert body["additionalModelRequestFields"] == {"thinking": ADAPTIVE}
        else:
            assert "additionalModelRequestFields" not in body


@pytest.mark.parametrize("redacted", [False, True])
def test_bedrock_sends_a_turns_reasoning_back_unchanged_and_outside_the_answer(
    monkeypatch: pytest.MonkeyPatch, redacted: bool
) -> None:
    wire = Wire(_reasoned_converse(redacted=redacted), CONVERSE_TEXT)
    answer, events = _bedrock(monkeypatch, wire, assistant_thinking="adaptive")
    first, second = wire.bodies
    reasoned = {"reasoningText": {"text": THINKING["thinking"], "signature": THINKING["signature"]}}
    use = {"toolUseId": TOOL_USE["id"], "name": TOOL_USE["name"], "input": TOOL_USE["input"]}
    assert second["messages"][1] == {
        "role": "assistant",
        "content": [
            {"reasoningContent": reasoned},
            *([{"reasoningContent": {"redactedContent": REDACTED["data"]}}] if redacted else []),
            {"toolUse": use},
        ],
    }
    assert "".join(answer.text) == ABSTAIN
    for reasoning in (SENTINEL, THINKING["signature"], REDACTED["data"]):
        assert reasoning not in _shown(answer, events) and reasoning not in json.dumps(first)


@pytest.mark.parametrize(
    ("first", "then"),
    [
        ({"reasoningContent": {"text": "a"}}, {"text": "b"}),
        ({"text": "a"}, {"reasoningContent": {"text": "b"}}),
        ({"reasoningContent": {"redactedContent": "YQ=="}}, {"reasoningContent": {"text": "b"}}),
        ({"reasoningContent": {"text": "a"}}, {"reasoningContent": {"unknown": "b"}}),
    ],
)
def test_a_bedrock_block_keeps_its_kind(first: dict[str, Any], then: dict[str, Any]) -> None:
    """Reasoning never becomes answer text, nor text reasoning, nor one kind of reasoning
    another."""
    parser = agent_bedrock.BedrockStream(model.Turn())
    parser.feed("messageStart", {"role": "assistant"})
    parser.feed("contentBlockDelta", {"contentBlockIndex": 0, "delta": first})
    with pytest.raises(AssistantUpstreamError):
        parser.feed("contentBlockDelta", {"contentBlockIndex": 0, "delta": then})


def test_bedrock_reasoning_past_its_bound_fails_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_bedrock, "MAX_REASONING_CHARS", 40)
    parser = agent_bedrock.BedrockStream(model.Turn())
    parser.feed("messageStart", {"role": "assistant"})
    delta = {"reasoningContent": {"text": SENTINEL}}
    parser.feed("contentBlockDelta", {"contentBlockIndex": 0, "delta": delta})
    with pytest.raises(AssistantUpstreamError):
        parser.feed("contentBlockDelta", {"contentBlockIndex": 0, "delta": delta})

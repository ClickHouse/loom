"""`assistant_thinking` asks a Claude model for adaptive thinking on the anthropic and
bedrock routes, and no request carries a `thinking` field while it is off or on another
route; a turn's reasoning blocks go back on the next request unchanged and in their
place, and never into the answer's text (docs/architecture/assistant.md#thinking)."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from server.assistant.app import ledger_facts, runtime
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


def test_a_thinking_start_that_carries_its_signature_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A thinking block's start may carry part of its signature, which its deltas extend."""
    signature = THINKING["signature"]
    thought = (
        {"type": "thinking", "thinking": "", "signature": signature[:8]},
        [
            {"type": "thinking_delta", "thinking": THINKING["thinking"]},
            {"type": "signature_delta", "signature": signature[8:]},
        ],
    )
    call = (
        {**TOOL_USE, "input": {}},
        [{"type": "input_json_delta", "partial_json": json.dumps(TOOL_USE["input"])}],
    )
    wire = Wire(_anthropic(thought, call, stop="tool_use"), ANTHROPIC_TEXT)
    answer, events, _ = _answer(monkeypatch, wire, assistant_thinking="adaptive")
    assert wire.bodies[1]["messages"][1]["content"] == [THINKING, TOOL_USE]
    assert "".join(answer.text) == ABSTAIN and signature not in _shown(answer, events)


def _refusal(message: str) -> httpx.Response:
    error = {"type": "invalid_request_error", "message": message}
    return httpx.Response(400, json={"type": "error", "error": error})


THINKING_REFUSED = (
    "thinking.type: Input tag 'adaptive' found using 'type' does not match any of the "
    "expected tags: 'disabled', 'enabled'"
)


# Refusals whose subject is the thinking field, in the forms a provider may word one: none
# is a captured message, so each form a refusal may take is listed.
REFUSALS_OF_THINKING = [
    THINKING_REFUSED,
    "thinking: Extra inputs are not permitted",
    "`thinking` is not supported for this model",
    "'thinking.type' is not supported for this model",
    "Thinking is not supported on this model",
    "adaptive thinking is not supported for this model",
    "`adaptive` thinking is not supported for this model",
    # It quotes an effort level and the effort key, which no effort rule reads first.
    "thinking is not supported with `effort` 'medium' on this model",
]


@pytest.mark.parametrize("message", REFUSALS_OF_THINKING)
def test_a_model_that_refuses_thinking_is_sent_none_in_later_answers(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, message: str
) -> None:
    wire = Wire(_refusal(message), ANTHROPIC_TEXT)
    _, events = _stream(
        monkeypatch, wire, assistant_thinking="adaptive", assistant_reasoning_effort="medium"
    )
    # Not sent again: the answer ends as the provider's refusal, and the field is logged.
    assert len(wire.requests) == 1 and events[-1]["error"]["reason"] == "provider_refused"
    assert traits.traits(MODELS["anthropic"]).refused == {"thinking"}
    assert f"the anthropic model {MODELS['anthropic']} refuses thinking" in caplog.text
    answer, _, _ = _answer(
        monkeypatch, wire, assistant_thinking="adaptive", assistant_reasoning_effort="medium"
    )
    assert "thinking" not in wire.bodies[1] and "".join(answer.text) == ABSTAIN
    # The effort was not what the model refused: it still goes.
    assert wire.bodies[1]["output_config"] == {"effort": "medium"}


@pytest.mark.parametrize(
    "message",
    [
        # A replayed block's, by its path and without it: thinking is named, not refused.
        "messages.1.content.0: Invalid signature in thinking block",
        "Invalid `signature` in `thinking` block",
        # Worded with another subject: a refusal Loom cannot tell is one of thinking.
        "This model does not support adaptive thinking",
    ],
)
def test_a_refusal_whose_subject_is_not_thinking_leaves_it_on_and_says_it_was_asked(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, message: str
) -> None:
    wire = Wire(_refusal(message), ANTHROPIC_TEXT)
    _, events = _stream(monkeypatch, wire, assistant_thinking="adaptive")
    assert events[-1]["error"]["reason"] == "provider_refused"
    assert "thinking" not in traits.traits(MODELS["anthropic"]).refused
    # The log says the request asked for thinking, the likely cause, without the message.
    asked = f"the anthropic model {MODELS['anthropic']} refused a request that asked for thinking"
    assert asked in caplog.text and message not in caplog.text
    _answer(monkeypatch, wire, assistant_thinking="adaptive")
    assert wire.bodies[1]["thinking"] == ADAPTIVE


def test_a_refusal_of_a_request_without_thinking_says_nothing_of_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    wire = Wire(_refusal("max_tokens: field required"))
    _stream(monkeypatch, wire)
    assert "thinking" not in caplog.text


def test_a_refusal_of_thinking_teaches_only_the_model_that_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Wire(_refusal(THINKING_REFUSED), ANTHROPIC_TEXT)
    _stream(monkeypatch, wire, assistant_thinking="adaptive")
    answer, _, _ = _answer(
        monkeypatch, wire, model_name="claude-opus-4-8", assistant_thinking="adaptive"
    )
    assert wire.bodies[1]["model"] == "claude-opus-4-8"
    assert wire.bodies[1]["thinking"] == ADAPTIVE and "".join(answer.text) == ABSTAIN
    assert "thinking" not in traits.traits("claude-opus-4-8").refused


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


def _reasoning(index: int) -> list[tuple[str, dict[str, Any]]]:
    """A Converse reasoning block at `index`: its text in pieces, then its signature."""
    return [
        _delta(index, {"reasoningContent": {"text": "Weigh the freeze policy first. "}}),
        _delta(index, {"reasoningContent": {"text": SENTINEL}}),
        _delta(index, {"reasoningContent": {"signature": THINKING["signature"]}}),
        _stop(index),
    ]


def _redacted(index: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        _delta(index, {"reasoningContent": {"redactedContent": REDACTED["data"]}}),
        _stop(index),
    ]


def _tool_use(index: int, use: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    start = {"toolUse": {"toolUseId": use["id"], "name": use["name"]}}
    return [
        ("contentBlockStart", {"contentBlockIndex": index, "start": start}),
        _delta(index, {"toolUse": {"input": json.dumps(use["input"])}}),
        _stop(index),
    ]


def _reasoned_converse(*, redacted: bool) -> bytes:
    """A Converse turn that reasons (in pieces, then signs), then calls a tool."""
    blocks = [*_reasoning(0), *(_redacted(1) if redacted else [])]
    tool_stop = ("messageStop", {"stopReason": "tool_use"})
    return _converse(*blocks, *_tool_use(2 if redacted else 1, TOOL_USE), tool_stop)


SECOND_USE = {**TOOL_USE, "id": "toolu-2", "input": {"memory_key": "deploy/window"}}


def _converse_use(use: dict[str, Any]) -> dict[str, Any]:
    return {"toolUse": {"toolUseId": use["id"], "name": use["name"], "input": use["input"]}}


REASONING_CONTENT = {
    "reasoningContent": {
        "reasoningText": {"text": THINKING["thinking"], "signature": THINKING["signature"]}
    }
}
REDACTED_CONTENT = {"reasoningContent": {"redactedContent": REDACTED["data"]}}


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
def test_bedrock_sends_a_turns_reasoning_back_unchanged(
    monkeypatch: pytest.MonkeyPatch, redacted: bool
) -> None:
    wire = Wire(_reasoned_converse(redacted=redacted), CONVERSE_TEXT)
    answer, _ = _bedrock(monkeypatch, wire, assistant_thinking="adaptive")
    blocks = [REASONING_CONTENT, *([REDACTED_CONTENT] if redacted else [])]
    content = [*blocks, _converse_use(TOOL_USE)]
    assert wire.bodies[1]["messages"][1] == {"role": "assistant", "content": content}
    assert "".join(answer.text) == ABSTAIN


@pytest.mark.parametrize("thinking", ["", "adaptive"])
def test_bedrock_reasoning_between_two_calls_keeps_its_place_and_is_shown_nowhere(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, thinking: str
) -> None:
    """Asked for or by the model's default, each reasoning block goes back where it stood
    among the turn's tool calls, and no frame, answer text, ledger fact, log line or the
    answer's state holds any of it."""
    caplog.set_level(logging.DEBUG)
    turn = _converse(
        *_reasoning(0),
        *_tool_use(1, TOOL_USE),
        *_redacted(2),
        *_tool_use(3, SECOND_USE),
        ("messageStop", {"stopReason": "tool_use"}),
    )
    wire = Wire(turn, CONVERSE_TEXT)
    answer, events = _bedrock(monkeypatch, wire, assistant_thinking=thinking)
    first, second = wire.bodies
    assert second["messages"][1]["content"] == [
        REASONING_CONTENT,
        _converse_use(TOOL_USE),
        REDACTED_CONTENT,
        _converse_use(SECOND_USE),
    ]
    assert answer.state is not None and "".join(answer.text) == ABSTAIN
    facts = ledger_facts.facts(
        answer.state,
        searched=answer.searched,
        coverage=answer.coverage,
        completion=answer.completion,
    )
    shown = [_shown(answer, events), json.dumps(facts), caplog.text, repr(answer.state)]
    for reasoning in (SENTINEL, THINKING["signature"], REDACTED["data"]):
        assert not [text for text in shown if reasoning in text]
        assert reasoning not in json.dumps(first)


def test_a_final_bedrock_turn_that_reasoned_streams_its_text_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = _converse(
        *_reasoning(0),
        _delta(1, {"text": ABSTAIN}),
        _stop(1),
        ("messageStop", {"stopReason": "end_turn"}),
    )
    wire = Wire(text)
    answer, events = _bedrock(monkeypatch, wire, assistant_thinking="adaptive")
    assert len(wire.requests) == 1 and "".join(answer.text) == ABSTAIN
    chunks = [
        e for e in events if isinstance(e, dict) and e.get("object") == "chat.completion.chunk"
    ]
    streamed = "".join(
        c["choices"][0]["delta"].get("content") or "" for c in chunks if c.get("choices")
    )
    assert streamed == ABSTAIN
    for reasoning in (SENTINEL, THINKING["signature"]):
        assert reasoning not in _shown(answer, events)


def test_bedrock_refuses_a_turn_past_64_reasoning_blocks() -> None:
    parser = agent_bedrock.BedrockStream(model.Turn())
    parser.feed("messageStart", {"role": "assistant"})
    delta = {"reasoningContent": {"signature": "c2ln"}}
    for index in range(64):
        parser.feed("contentBlockDelta", {"contentBlockIndex": index, "delta": delta})
        parser.feed("contentBlockStop", {"contentBlockIndex": index})
    with pytest.raises(AssistantUpstreamError):
        parser.feed("contentBlockDelta", {"contentBlockIndex": 64, "delta": delta})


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

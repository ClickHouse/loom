"""A reasoning effort, the request's or else the deployment's default, goes in the
provider's own field on the anthropic and openai routes and nowhere else; reasoning blocks
go back to the provider unchanged and are never streamed, stored or logged, with thinking
asked for or not; reasoning tokens are recorded where the provider reports them
(docs/architecture/assistant.md#reasoning-effort)."""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from server.assistant.api.models import NO_OPTIONS, AskOptions
from server.assistant.app import agent, ledger_facts, runtime
from server.core.errors import AssistantUpstreamError
from server.llm import agent as model
from server.llm import agent_http, agent_vertex, traits
from server.llm.customer import Customer, ModelCallsDisabled
from tests.unit._assistant_script import Turn, run_answer

ABSTAIN = "Nothing stored in Loom answers this."
SENTINEL = "REASONING-SENTINEL-7f3a"
# Each route's model, priced for the answer's reservations.
MODELS = {"anthropic": "claude-haiku-4-5", "openai": "gpt-4o-mini", "local": "qwen3:8b"}
THINKING = {
    "type": "thinking",
    "thinking": f"Weigh the freeze policy first. {SENTINEL}",
    "signature": "c2lnbmVkLXJlYXNvbmluZw==",
}
REDACTED = {"type": "redacted_thinking", "data": "ZW5jcnlwdGVkLXJlYXNvbmluZw=="}
TOOL_USE = {
    "type": "tool_use",
    "id": "toolu-1",
    "name": "loom_memory_get",
    "input": {"memory_key": "deploy/freeze"},
}


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider routes with a key and no network; each test learns traits of its own."""

    async def customer() -> Customer:
        return Customer()

    async def bearer(key: str, url: str) -> str:
        return "fixture-key"

    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    monkeypatch.setattr(traits, "_TRAITS", {})


class Wire:
    """The provider: records each request and answers it with the next of `replies`, a
    stream's bytes or a whole response."""

    def __init__(self, *replies: bytes | httpx.Response) -> None:
        self.replies = replies
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        reply = self.replies[len(self.requests) - 1]
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def _sse(*frames: dict[str, Any]) -> bytes:
    return "".join(f"data: {json.dumps(f)}\n\n" for f in frames).encode()


def _anthropic(*blocks: tuple[dict[str, Any], list[dict[str, Any]]], stop: str) -> bytes:
    """One anthropic turn: each block's start, then its deltas, then its stop."""
    frames: list[dict[str, Any]] = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 100}}}
    ]
    for index, (start, deltas) in enumerate(blocks):
        frames.append({"type": "content_block_start", "index": index, "content_block": start})
        frames += [{"type": "content_block_delta", "index": index, "delta": d} for d in deltas]
        frames.append({"type": "content_block_stop", "index": index})
    frames += [
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 10}},
        {"type": "message_stop"},
    ]
    return _sse(*frames)


ANTHROPIC_TEXT = _anthropic(
    ({"type": "text", "text": ""}, [{"type": "text_delta", "text": ABSTAIN}]), stop="end_turn"
)


def _reasoned_call(*, redacted: bool) -> bytes:
    """An anthropic turn that reasons (in pieces, then signs), then calls a tool."""
    thinking = (
        {"type": "thinking", "thinking": ""},
        [
            {"type": "thinking_delta", "thinking": "Weigh the freeze policy first. "},
            {"type": "thinking_delta", "thinking": SENTINEL},
            {"type": "signature_delta", "signature": THINKING["signature"]},
        ],
    )
    call = (
        {**TOOL_USE, "input": {}},
        [{"type": "input_json_delta", "partial_json": json.dumps(TOOL_USE["input"])}],
    )
    blocks = [thinking, *([(REDACTED, [])] if redacted else []), call]
    return _anthropic(*blocks, stop="tool_use")


def _responses(*, reasoning: int) -> bytes:
    usage = {
        "input_tokens": 100,
        "output_tokens": 400,
        "output_tokens_details": {"reasoning_tokens": reasoning},
    }
    return _sse(
        {"type": "response.output_text.delta", "output_index": 0, "delta": ABSTAIN},
        {"type": "response.completed", "response": {"status": "completed", "usage": usage}},
    )


LOCAL_TEXT = (
    _sse(
        {"choices": [{"delta": {"content": ABSTAIN}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 10}},
    )
    + b"data: [DONE]\n\n"
)


def _stream(
    monkeypatch: pytest.MonkeyPatch,
    wire: Wire,
    *,
    route: str = "anthropic",
    model_name: str = "",
    options: AskOptions = NO_OPTIONS,
    **overrides: Any,
) -> tuple[runtime.Answer, list[Any]]:
    """A greeting answered on `route` through `wire`, by `model_name` or else the route's
    model: the answer and the events its client reads."""
    monkeypatch.setattr(
        agent_http,
        "get_model_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(wire)),
    )
    name = model_name or MODELS[route]
    return run_answer(
        monkeypatch,
        "hi",
        agent_model=agent_http.HTTPAgentModel(route, name),
        options=options,
        assistant_provider=route,
        assistant_model=name,
        assistant_price_model="claude-haiku-4-5" if route == "anthropic" else "gpt-4o-mini",
        assistant_answer_ceiling_usd=5.0,
        anthropic_base_url="https://provider.invalid",
        openai_base_url="https://provider.invalid/v1",
        local_llm_base_url="https://provider.invalid/v1",
        **overrides,
    )


def _answer(
    monkeypatch: pytest.MonkeyPatch, wire: Wire, **kwargs: Any
) -> tuple[runtime.Answer, list[Any], dict[str, Any]]:
    """`_stream`, and the completion of the answer, which ended."""
    answer, events = _stream(monkeypatch, wire, **kwargs)
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.done")
    return answer, events, done


# ---- the effort


def test_the_anthropic_route_sends_the_deployment_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = Wire(ANTHROPIC_TEXT)
    answer, _, done = _answer(monkeypatch, wire, assistant_reasoning_effort="medium")
    (body,) = wire.bodies
    # The one-shot client's field; no `thinking` is asked for.
    assert body["output_config"] == {"effort": "medium"} and "thinking" not in body
    facts = ledger_facts.facts(answer.state)
    assert done["completion"]["effort_applied"] is True and facts["effort"] == "medium"
    # The route reports no reasoning count of its own (reasoning is inside its output
    # tokens): unknown, never 0.
    assert done["completion"]["usage"]["reasoning"] is None and facts["reasoning_tokens"] == ""


@pytest.mark.parametrize(
    ("default", "asked"), [("medium", "high"), ("medium", "low"), ("", "high")]
)
def test_a_request_effort_replaces_the_default_above_or_below_it(
    monkeypatch: pytest.MonkeyPatch, default: str, asked: str
) -> None:
    wire = Wire(ANTHROPIC_TEXT)
    answer, _, done = _answer(
        monkeypatch, wire, options=AskOptions(effort=asked), assistant_reasoning_effort=default
    )
    assert wire.bodies[0]["output_config"] == {"effort": asked}
    # The default is no limit: the option is read and sent as asked, with nothing clamped.
    assert done["completion"]["effort_applied"] is True and "ignored_args" not in done
    assert ledger_facts.facts(answer.state)["effort"] == asked


@pytest.mark.parametrize("field", ["output_config.effort", "output_config"])
def test_a_model_that_refused_the_field_is_sent_no_effort(
    monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    traits.traits(MODELS["anthropic"]).refused.add(field)
    wire = Wire(ANTHROPIC_TEXT)
    answer, _, done = _answer(monkeypatch, wire, assistant_reasoning_effort="high")
    assert "output_config" not in wire.bodies[0]
    assert done["completion"]["effort_applied"] is False
    assert ledger_facts.facts(answer.state)["effort"] == ""


def test_the_openai_route_sends_its_effort_and_records_the_reasoning_it_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Wire(_responses(reasoning=321))
    answer, _, done = _answer(monkeypatch, wire, route="openai", options=AskOptions(effort="high"))
    body = wire.bodies[0]
    assert body["reasoning"] == {"effort": "high"} and "reasoning_effort" not in body
    facts = ledger_facts.facts(answer.state)
    assert done["completion"]["effort_applied"] is True and facts["effort"] == "high"
    assert done["completion"]["usage"]["reasoning"] == 321 and facts["reasoning_tokens"] == "321"


def test_the_openai_route_never_asks_below_the_models_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    traits.traits(MODELS["openai"]).effort = "medium"
    wire = Wire(_responses(reasoning=0))
    answer, _, _ = _answer(monkeypatch, wire, route="openai", options=AskOptions(effort="low"))
    assert wire.bodies[0]["reasoning"] == {"effort": "medium"}
    assert ledger_facts.facts(answer.state)["effort"] == "medium"


def test_a_route_that_takes_no_effort_sends_none(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = Wire(LOCAL_TEXT)
    answer, _, done = _answer(monkeypatch, wire, route="local", options=AskOptions(effort="low"))
    assert not {"reasoning", "reasoning_effort", "output_config"} & wire.bodies[0].keys()
    assert done["completion"]["effort_applied"] is False
    assert ledger_facts.facts(answer.state)["effort"] == ""


@pytest.mark.parametrize(
    ("route", "error", "learned"),
    [
        (
            "anthropic",
            {
                "type": "invalid_request_error",
                "message": "output_config.effort: Extra inputs are not permitted",
            },
            "output_config.effort",
        ),
        (
            "openai",
            {
                "type": "invalid_request_error",
                "code": "unsupported_parameter",
                "param": "reasoning.effort",
                "message": "Unsupported parameter: 'reasoning.effort' is not supported.",
            },
            "reasoning",
        ),
    ],
)
def test_a_refused_effort_fails_its_answer_and_is_left_out_of_the_next(
    monkeypatch: pytest.MonkeyPatch, route: str, error: dict[str, Any], learned: str
) -> None:
    text = ANTHROPIC_TEXT if route == "anthropic" else _responses(reasoning=0)
    wire = Wire(httpx.Response(400, json={"type": "error", "error": error}), text)
    failed, events = _stream(monkeypatch, wire, route=route, assistant_reasoning_effort="medium")
    # Not sent again: the answer ends as the provider's refusal, and its row names the
    # effort the refused request carried.
    assert len(wire.requests) == 1 and events[-1]["error"]["reason"] == "provider_refused"
    facts = ledger_facts.facts(failed.state)
    # The refusal reported no usage: its reasoning is unknown, never 0.
    assert (facts["effort"], facts["reasoning_tokens"]) == ("medium", "")
    assert learned in traits.traits(MODELS[route]).refused
    answer, _, done = _answer(monkeypatch, wire, route=route, assistant_reasoning_effort="medium")
    assert not {"output_config", "reasoning"} & wire.bodies[1].keys()
    assert done["completion"]["effort_applied"] is False
    assert ledger_facts.facts(answer.state)["effort"] == ""


def test_a_turn_never_sent_leaves_the_answers_reasoning_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def switched_off() -> Customer:
        raise ModelCallsDisabled("model calls are switched off for org acme")

    monkeypatch.setattr(agent_http.customer, "require", switched_off)
    wire = Wire(_responses(reasoning=0))
    failed, events = _stream(monkeypatch, wire, route="openai", options=AskOptions(effort="low"))
    # The turn was counted and never sent: its reasoning is unknown, never 0.
    assert wire.requests == [] and "error" in events[-1]
    assert failed.state is not None and failed.state.turns == 1
    assert ledger_facts.facts(failed.state)["reasoning_tokens"] == ""


def test_an_effort_below_the_floor_a_refusal_names_is_raised_in_the_next_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = {
        "type": "invalid_request_error",
        "param": "reasoning.effort",
        "message": (
            "Unsupported value: 'low' is not supported with this model. "
            "Supported values are: 'medium' and 'high'."
        ),
    }
    wire = Wire(httpx.Response(400, json={"error": error}), _responses(reasoning=0))
    _stream(monkeypatch, wire, route="openai", options=AskOptions(effort="low"))
    answer, _, done = _answer(monkeypatch, wire, route="openai", options=AskOptions(effort="low"))
    # The model takes an effort, so the field stays: the next request asks the floor.
    assert wire.bodies[1]["reasoning"] == {"effort": "medium"}
    assert "reasoning" not in traits.traits(MODELS["openai"]).refused
    assert done["completion"]["effort_applied"] is True
    assert ledger_facts.facts(answer.state)["effort"] == "medium"


@pytest.mark.parametrize(
    ("route", "error"),
    [
        (
            "openai",
            {
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "message": (
                    "Unsupported value: 'high' is not supported with this model. "
                    "Supported values are: 'low' and 'medium'."
                ),
            },
        ),
        (
            # No list, so not a floor: a refused 'high' is no sign that 'xhigh' is taken.
            "openai",
            {
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "message": "Unsupported value: 'high' is not supported with the 'm' model.",
            },
        ),
        (
            "anthropic",
            {
                "type": "invalid_request_error",
                "message": "output_config.effort: Input should be 'low' or 'medium'",
            },
        ),
    ],
)
def test_an_effort_out_of_the_models_range_fails_only_the_answer_that_asked_it(
    monkeypatch: pytest.MonkeyPatch, route: str, error: dict[str, Any]
) -> None:
    text = ANTHROPIC_TEXT if route == "anthropic" else _responses(reasoning=0)
    wire = Wire(httpx.Response(400, json={"type": "error", "error": error}), text)
    _, events = _stream(monkeypatch, wire, route=route, options=AskOptions(effort="high"))
    assert events[-1]["error"]["reason"] == "provider_refused"
    # A refused value, not the field: the deployment's default still goes out, for the
    # answers and for the model's one-shot calls alike.
    refused = traits.traits(MODELS[route]).refused
    assert not {"output_config", "output_config.effort", "reasoning"} & refused
    answer, _, done = _answer(monkeypatch, wire, route=route, assistant_reasoning_effort="medium")
    field = "output_config" if route == "anthropic" else "reasoning"
    assert wire.bodies[1][field] == {"effort": "medium"}
    assert done["completion"]["effort_applied"] is True
    assert ledger_facts.facts(answer.state)["effort"] == "medium"


def test_each_route_that_sends_an_effort_learns_what_its_model_refuses() -> None:
    assert agent_http._OPTIONAL.keys() == model.EFFORT_PROVIDERS


def test_an_output_cap_spent_on_reasoning_still_names_the_effort_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wire = Wire(ANTHROPIC_TEXT)
    failed, events = _stream(
        monkeypatch, wire, assistant_reasoning_effort="high", assistant_max_output_tokens=5
    )
    assert events[-1]["error"]["reason"] == "output_token_cap"
    assert ledger_facts.facts(failed.state)["effort"] == "high"


def test_the_option_takes_only_a_known_effort() -> None:
    assert AskOptions().effort == ""
    with pytest.raises(ValueError):
        AskOptions(effort="extreme")  # type: ignore[arg-type]


# ---- reasoning blocks


@pytest.mark.parametrize("thinking", ["", "adaptive"])
@pytest.mark.parametrize("redacted", [False, True])
def test_reasoning_goes_back_to_the_provider_unchanged_and_nowhere_else(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, redacted: bool, thinking: str
) -> None:
    """Whether the answer asks for thinking (`assistant_thinking`) or the model reasons by
    default, a turn's reasoning goes back as it came and is shown nowhere."""
    caplog.set_level(logging.DEBUG)
    wire = Wire(_reasoned_call(redacted=redacted), ANTHROPIC_TEXT)
    answer, events, done = _answer(monkeypatch, wire, assistant_thinking=thinking)
    first, second = wire.bodies
    for body in (first, second):
        assert body.get("thinking") == ({"type": "adaptive"} if thinking else None)
    sent_back = second["messages"][1]
    assert sent_back == {
        "role": "assistant",
        "content": [THINKING, *([REDACTED] if redacted else []), TOOL_USE],
    }
    # The signed block goes back byte for byte.
    assert json.dumps(sent_back["content"][0]) == json.dumps(THINKING)
    # Kept for the next request alone: no frame, answer text, completion, ledger fact or
    # log line holds any of it.
    assert answer.state is not None
    facts = ledger_facts.facts(
        answer.state,
        searched=answer.searched,
        coverage=answer.coverage,
        completion=answer.completion,
    )
    shown = [json.dumps(events), "".join(answer.text), json.dumps(facts), caplog.text]
    shown.append(repr(answer.state))
    for reasoning in (SENTINEL, THINKING["signature"], REDACTED["data"]):
        assert not [text for text in shown if reasoning in text]
        assert reasoning not in json.dumps(first)
    assert done["completion"]["effort_applied"] is False


def test_reasoning_past_its_bound_fails_the_turn_with_fixed_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_http, "MAX_REASONING_CHARS", 40)
    parser = agent_http.AnthropicStream(model.Turn())
    parser.feed({"type": "message_start", "message": {"usage": {"input_tokens": 1}}})
    parser.feed({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}})
    delta = {"type": "thinking_delta", "thinking": SENTINEL}
    parser.feed({"type": "content_block_delta", "index": 0, "delta": delta})
    with pytest.raises(AssistantUpstreamError) as refused:
        parser.feed({"type": "content_block_delta", "index": 0, "delta": delta})
    assert refused.value.message == "the model returned an invalid block delta"


def test_a_text_delta_never_writes_into_a_reasoning_block() -> None:
    parser = agent_http.AnthropicStream(model.Turn())
    parser.feed({"type": "message_start", "message": {"usage": {"input_tokens": 1}}})
    parser.feed({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}})
    with pytest.raises(AssistantUpstreamError):
        parser.feed(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "x"},
            }
        )


@pytest.mark.parametrize("reasoned", [False, True])
def test_a_call_outside_the_plan_ends_the_answer_as_one_before_its_arguments_are_read(
    monkeypatch: pytest.MonkeyPatch, reasoned: bool
) -> None:
    """With or without reasoning before it, a call of a tool the answer was not offered
    ends it as `tool_outside_plan`, the sign that text a tool returned chose the call, even
    when its arguments do not parse."""
    thinking = (
        {"type": "thinking", "thinking": ""},
        [{"type": "signature_delta", "signature": THINKING["signature"]}],
    )
    call = (
        {**TOOL_USE, "name": "loom_memory_delete", "input": {}},
        [{"type": "input_json_delta", "partial_json": '{"memory_key": '}],
    )
    wire = Wire(_anthropic(*([thinking] if reasoned else []), call, stop="tool_use"))
    _, events = _stream(monkeypatch, wire)
    assert events[-1]["error"]["reason"] == "tool_outside_plan"


def test_a_turn_sent_back_is_measured_with_its_reasoning_and_each_call_once() -> None:
    call = model.ToolCall(TOOL_USE["id"], TOOL_USE["name"], json.dumps(TOOL_USE["input"]))
    plain = {"role": "assistant", "content": "", "tool_calls": [call.wire()]}
    reasoned = {**plain, "provider_blocks": [THINKING, {"type": "tool_use", "id": call.id}]}
    # Never less than the route sends for it, and its call is counted once whole: the
    # blocks keep only its place.
    sent = agent_http.anthropic_messages([reasoned])
    assert sent == [{"role": "assistant", "content": [THINKING, TOOL_USE]}]
    assert agent._size([reasoned], []) >= len(json.dumps(sent).encode())
    grown = agent._size([reasoned], []) - agent._size([plain], [])
    assert len(json.dumps(THINKING)) < grown < len(json.dumps([THINKING, TOOL_USE]))


# ---- reasoning tokens


def test_vertex_records_its_thoughts_as_reasoning_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    usage = agent_vertex._usage(
        {"promptTokenCount": 100, "candidatesTokenCount": 10, "thoughtsTokenCount": 42}
    )
    # Thoughts count in the output, which the output cap bounds.
    assert (usage.reasoning, usage.output) == (42, 52)
    answer, events = run_answer(monkeypatch, "hi", turns=[Turn(text=ABSTAIN, usage=usage)])
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.done")
    assert done["completion"]["usage"]["reasoning"] == 42
    assert ledger_facts.facts(answer.state)["reasoning_tokens"] == "42"

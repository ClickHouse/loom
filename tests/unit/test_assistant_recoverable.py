"""A refusal of an answer's tool call that the model can correct comes back to it as the
call's result, Loom's code and message alone; any other ends the answer under fixed
text (docs/architecture/assistant.md#recoverable-results)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.app import ledger_facts, tools
from server.assistant.domain.recoverable import (
    MESSAGE_MAX,
    Recoverable,
    classify,
    list_cap_refusal,
    schema_refusal,
)
from server.core.errors import (
    AssistantUpstreamError,
    AuthInsufficientError,
    LoomServerError,
    RateLimitedError,
)
from server.llm.customer import ModelCallsDisabled
from server.observability import metrics
from tests.unit._assistant_script import Turn, run_answer

SEARCH = "loom_knowledge_search"
SECRET = "acme-internal-7f3a"


@pytest.mark.parametrize(
    ("body", "text", "expected"),
    [
        (
            {"code": "VALIDATION_FAILED", "category": "input", "message": "until is before since"},
            "",
            Recoverable("VALIDATION_FAILED", "until is before since"),
        ),
        # Without a message of its own the tool's text says it, whitespace collapsed.
        (
            {"code": "BAD_REQUEST", "category": "input"},
            "the  cursor\nis not this search's",
            Recoverable("BAD_REQUEST", "the cursor is not this search's"),
        ),
        # Without a category, the class of its code and status.
        (
            {"code": "RESOURCE_NOT_FOUND", "status": 404, "message": "no such page"},
            "",
            Recoverable("RESOURCE_NOT_FOUND", "no such page"),
        ),
        (
            {"abstain_code": "page_expired", "message": "run the search again"},
            "",
            Recoverable("PAGE_EXPIRED", "run the search again"),
        ),
        ({"code": "AUTH_INSUFFICIENT", "category": "auth", "message": "no"}, "", None),
        ({"code": "AUTH_INSUFFICIENT", "status": 403}, "", None),
        ({"code": "RATE_LIMITED", "status": 429}, "", None),
        ({"code": "BACKEND_UNAVAILABLE", "category": "dependency"}, "", None),
        # A body that says neither its category nor its status ends the answer.
        ({"code": "INTERNAL_ERROR"}, "", None),
        # Only a code Loom answers with is ever shown or counted.
        ({"code": "not a code", "category": "input"}, "", None),
        ({"code": 422, "category": "input"}, "", None),
        ({"category": "input", "message": "no code"}, "", None),
        (None, "anything", None),
    ],
)
def test_only_an_input_refusal_is_recoverable(
    body: dict[str, Any] | None, text: str, expected: Recoverable | None
) -> None:
    assert classify(body, text) == expected


def test_the_model_reads_the_code_and_message_alone() -> None:
    body = {
        "code": "VALIDATION_FAILED",
        "category": "input",
        "message": "x" * (MESSAGE_MAX + 50),
        "detail": SECRET,
        "statement": f"SELECT {SECRET}",
    }
    got = classify(body, SECRET)
    assert got is not None
    result = got.result()
    assert list(result) == ["error"] and set(result["error"]) == {"code", "message"}
    assert len(result["error"]["message"]) == MESSAGE_MAX
    assert result["error"]["message"].endswith("…")
    assert SECRET not in json.dumps(result)


def test_the_host_refusals_name_what_the_tool_takes() -> None:
    assert schema_refusal(["query", "top_k"]).message == (
        "This tool takes only these arguments: query, top_k."
    )
    assert list_cap_refusal("kinds", 1).message == "`kinds` takes at most 1 value in an answer."
    assert list_cap_refusal("tags", 3).message == "`tags` takes at most 3 values in an answer."


def _replying(monkeypatch: pytest.MonkeyPatch, reply: tools.Reply) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        sent.append(args)
        return reply

    monkeypatch.setattr(tools.Tools, "_request", request)
    return sent


@pytest.mark.parametrize(
    ("body", "error", "reason"),
    [
        (
            {"code": "AUTH_INSUFFICIENT", "category": "auth", "message": SECRET},
            AuthInsufficientError,
            "subject_refused",
        ),
        ({"code": "MODEL_CALLS_DISABLED", "message": SECRET}, ModelCallsDisabled, None),
        ({"code": "INTERNAL_ERROR", "message": SECRET}, AssistantUpstreamError, "tool_failed"),
        (
            {"code": "BACKEND_UNAVAILABLE", "category": "dependency", "message": SECRET},
            AssistantUpstreamError,
            "tool_failed",
        ),
    ],
)
def test_a_refusal_the_model_cannot_correct_ends_the_answer_under_fixed_text(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
    error: type[LoomServerError],
    reason: str | None,
) -> None:
    _replying(monkeypatch, tools.Refusal(body, SECRET))
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    with pytest.raises(error) as ended:
        asyncio.run(native.call(SEARCH, {"query": "q"}, origin="model_tool"))
    assert ended.value.extra.get("reason") == reason
    assert SECRET not in str(ended.value) and SECRET not in json.dumps(ended.value.extra)


def test_a_rate_limited_call_ends_the_answer_with_its_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    _replying(monkeypatch, tools.Refusal({"code": "RATE_LIMITED", "retry_after_s": 7}, ""))
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    with pytest.raises(RateLimitedError) as ended:
        asyncio.run(native.call(SEARCH, {"query": "q"}, origin="model_tool"))
    assert ended.value.extra["retry_after_s"] == 7


def test_a_recoverable_call_counts_against_the_tool_budget_and_leaves_no_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "until is before since"}
    _replying(monkeypatch, tools.Refusal(body, ""))
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_recoverable", counted.append)
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    refused = asyncio.run(native.call(SEARCH, {"query": "q"}, origin="model_tool"))
    assert (refused.outcome, refused.receipt) == ("recoverable", None)
    assert refused.result == {"error": {"code": "VALIDATION_FAILED", "message": body["message"]}}
    assert (native.calls_used, native.receipts, counted) == (1, [], ["VALIDATION_FAILED"])


def test_an_argument_the_tool_does_not_offer_is_refused_unsent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _replying(monkeypatch, {"results": []})
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    refused = asyncio.run(
        native.call(SEARCH, {"query": "q", "rerank_model": SECRET}, origin="model_tool")
    )
    assert (refused.outcome, refused.code, sent) == ("recoverable", "VALIDATION_FAILED", [])
    assert SECRET not in json.dumps(refused.result) and "rerank_model" not in json.dumps(
        refused.result
    )
    assert native.calls_used == 1


def _refusing(refused: dict[str, Any], body: dict[str, Any]) -> Any:
    """Tool answers: an MCP refusal with `body` for a search sent as `refused`, no hits for
    any other call."""

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | Response:
        if name == SEARCH and all(args.get(k) == v for k, v in refused.items()):
            result = {"isError": True, "content": [], "structuredContent": body}
            return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})
        return {"results": []}

    return answer


def test_the_model_corrects_a_refused_argument_and_the_answer_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = {"query": "freeze", "since": "2026-02-01T00:00:00Z", "until": "2026-01-01T00:00:00Z"}
    body = {
        "code": "VALIDATION_FAILED",
        "category": "input",
        "message": "until is before since",
        "detail": SECRET,
    }
    answer, events = run_answer(
        monkeypatch,
        "When did deploys freeze?",
        turns=[
            Turn(calls=[(SEARCH, window)]),
            Turn(calls=[(SEARCH, {**window, "until": "2026-03-01T00:00:00Z"})]),
            "Nothing stored in Loom answers this.",
        ],
        tools_answer=_refusing(window, body),
        live=True,
    )
    tools_seen = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.tool"]
    assert [e["outcome"] for e in tools_seen] == ["recoverable", "ok"]
    assert answer.state is not None
    refused = answer.state.calls[2]
    assert refused.result == {"error": {"code": "VALIDATION_FAILED", "message": body["message"]}}
    assert SECRET not in json.dumps([c.result for c in answer.state.calls])
    # The refused call was counted, and its step shows it failed.
    completion = next(e["completion"] for e in events if isinstance(e, dict) and "completion" in e)
    assert completion["tool_calls"] == 4
    assert [s.ok for s in answer.state.steps if s.origin == "model_tool"] == [False, True]
    assert ledger_facts.facts(answer.state)["recoverable_codes"] == "VALIDATION_FAILED:1"


def test_an_error_result_is_no_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    """The text of a refusal is never a receipt: a citation of what it said is not
    verified."""
    body = {
        "code": "VALIDATION_FAILED",
        "category": "input",
        "message": "handbook/deploys.md: Deploys freeze from Friday noon.",
    }
    answer, _ = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[
            Turn(calls=[(SEARCH, {"query": "freeze"})]),
            "Deploys freeze from Friday noon [doc:handbook/deploys.md § Deploys > Freeze].",
        ],
        tools_answer=_refusing({"query": "freeze"}, body),
    )
    assert answer.state is not None
    # The host's two reads hold the only receipts.
    assert [r.origin for r in answer.state.receipts] == ["host_context"] * 2
    assert answer.support == "unsupported"
    assert not [c for c in answer.citations if c.verified]

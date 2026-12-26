"""An answer whose citations or names fail their check gets one correction turn: the text
so far is voided on the stream, the model is told each failed item and why, and the
answer it writes again is the one checked and kept. A second failure is marked, or with
`require_quotes` refuses the answer; `citation_retry: false` and an answer with no room
for the turn skip it, and a correction turn that cannot finish ends on the first text.
The chat route and `assistant.ask` both take the two options."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import NO_OPTIONS, AskOptions, AssistantAskInput
from server.assistant.app import agent, answer_record, ask, evidence, runtime
from server.assistant.domain import corrections
from server.assistant.domain.answer_set import AnswerSet
from server.assistant.domain.corrections import REASON_TEXT
from server.assistant.domain.instructions import QUOTES_REQUIRED
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport.arg_check import ignored_block
from tests.unit._assistant_script import ScriptedModel, ToolAnswer, Turn, run_answer
from tests.unit.test_assistant_authorization import HEADERS, NS, QUESTION, ROUTE
from tests.unit.test_assistant_authorization import auth_off as auth_off  # the fixture
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

REFUND = "Refunds take five business days once the parcel is back."
HIT = {
    "source_uri": "handbook/refunds.md",
    "chunk_idx": 0,
    "section": "Refunds",
    "title": "Refund handbook",
    "content": f"{REFUND} Store credit is instant.",
    "namespace": "",
}
GOOD = f'Five business days [doc:handbook/refunds.md § Refunds | "{REFUND}"].'
WRONG_QUOTE = '[doc:handbook/refunds.md § Refunds | "Refunds take ten business days."]'
BAD = f"Ten business days {WRONG_QUOTE}."
ASKED = "How long do refunds take?"
SEARCH = "loom_knowledge_search"
READ = Turn(calls=[(SEARCH, {"query": "refund window"})])
SHAPE = ["text", "loom.text_retry", "text", "loom.text_done", "loom.citations", "[DONE]"]
# A correction turn that cannot finish: the first text again after a second retry.
RESTORED = [
    "text",
    "loom.text_retry",
    "loom.text_retry",
    "text",
    "loom.text_done",
    "loom.citations",
    "[DONE]",
]


def _tools(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": [HIT] if name == SEARCH else []}


def _answer(
    monkeypatch: pytest.MonkeyPatch,
    turns: list[Turn | str],
    *,
    tools_answer: ToolAnswer = _tools,
    citation_retry: bool = True,
    require_quotes: bool = False,
    **overrides: Any,
) -> tuple[Any, list[Any], ScriptedModel]:
    """The answer, its streamed events and its model under the request's citation options;
    `overrides` are settings."""
    scripted = ScriptedModel(turns)
    answer, events = run_answer(
        monkeypatch,
        ASKED,
        agent_model=scripted,
        tools_answer=tools_answer,
        live=True,
        options=AskOptions(citation_retry=citation_retry, require_quotes=require_quotes),
        **overrides,
    )
    return answer, events, scripted


def _shape(events: list[Any]) -> list[str]:
    """The stream as a client reads it: text deltas, the retry, the end of the text, the
    checks and the end of the stream."""
    shape = []
    for e in events:
        if e == "[DONE]":
            shape.append(e)
        elif "error" in e:
            shape.append("error")
        elif e.get("object") in ("loom.text_retry", "loom.text_done", "loom.citations"):
            shape.append(e["object"])
        elif any(c.get("delta", {}).get("content") for c in e.get("choices", [])):
            shape.append("text")
    return shape


def _correction(model: ScriptedModel) -> str:
    """The correction message the model got: each request holds the answer's messages so
    far, which later turns extend."""
    return next(
        m["content"]
        for m in model.requests[-1]
        if m["role"] == "user" and m["content"].startswith("Some citations")
    )


def _citations(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")


def _ended_on_the_first_text(answer: Any, events: list[Any]) -> None:
    """The answer ended as one without a correction turn does: its first text and that
    text's check, after the retry that voids what the correction turn streamed."""
    assert _shape(events) == RESTORED
    assert "".join(answer.text) == BAD
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])


def _model_reads(answer: Any) -> list[str]:
    return [r.op for r in answer.state.receipts if r.origin == "model_tool"]


def test_a_failed_quote_gets_one_correction_turn_and_the_corrected_text_is_kept(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, GOOD])
    assert _shape(events) == SHAPE
    assert "".join(answer.text) == GOOD
    (cited,) = _citations(events)["citations"]
    assert (cited["verified"], cited["quote"]) == (True, REFUND)
    assert answer.support == "supported"
    # The second request holds the voided answer and the message naming its failure.
    assert len(model.requests) == 2
    assert all(QUOTES_REQUIRED not in m["content"] for m in model.requests[0])
    voided, correction = model.requests[1][-2:]
    assert voided == {"role": "assistant", "content": BAD}
    assert correction["role"] == "user"
    assert correction["content"] == corrections.message([(WRONG_QUOTE, "quote_not_found")], [])
    assert f"- {WRONG_QUOTE}: {REASON_TEXT['quote_not_found']}" in correction["content"]


def test_the_correction_message_holds_the_failed_citation_and_not_the_text_read(monkeypatch):
    _, _, model = _answer(monkeypatch, [BAD, GOOD])
    correction = model.requests[1][-1]["content"]
    assert WRONG_QUOTE in correction
    assert REFUND not in correction and "Store credit" not in correction


def test_a_correction_turn_may_read_before_it_writes(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, READ, GOOD])
    lead = _correction(model).splitlines()[0]
    assert lead.endswith(
        "You may first read what you have not read yet; a repeated read is refused."
    )
    assert len(model.requests) == 3 and _shape(events) == SHAPE
    assert "".join(answer.text) == GOOD
    assert [c.verified for c in answer.citations] == [True]


@pytest.mark.parametrize(
    ("steps", "turns", "reads"),
    [(2, [BAD, READ], False), (3, [BAD, READ, Turn(calls=[(SEARCH, {"query": "store"})])], True)],
    ids=["asks-to-read-on-the-last-step", "reads-then-asks-again-on-the-last-step"],
)
def test_a_correction_turn_with_no_turn_left_to_write_ends_on_the_first_text(
    monkeypatch, steps, turns, reads
):
    answer, events, model = _answer(monkeypatch, turns, assistant_max_steps=steps)
    assert len(model.requests) == steps
    assert _correction(model) == corrections.message(
        [(WRONG_QUOTE, "quote_not_found")], [], reads=reads
    )
    _ended_on_the_first_text(answer, events)
    # The read asked for on the last step never ran.
    assert len(_model_reads(answer)) == (1 if reads else 0)


def test_a_correction_turn_asking_for_more_tool_calls_than_are_left_ends_on_the_first_text(
    monkeypatch,
):
    # The wrap-up would ask the answer to finish with one call left.
    monkeypatch.setattr(agent.budgets, "wrap_up_due", lambda *_: None)
    plain, _, _ = _answer(monkeypatch, [BAD, GOOD])
    host = plain.state.calls_used
    two = Turn(calls=[(SEARCH, {"query": "refund policy"}), (SEARCH, {"query": "store credit"})])
    answer, events, model = _answer(monkeypatch, [BAD, two], assistant_max_tool_calls=host + 1)
    # One call was left, so the message invited a read; the turn asked for two.
    assert len(model.requests) == 2
    assert _correction(model) == corrections.message([(WRONG_QUOTE, "quote_not_found")], [])
    _ended_on_the_first_text(answer, events)
    assert _model_reads(answer) == []


def test_a_correction_turn_whose_reads_pass_the_context_bound_ends_on_the_first_text(
    monkeypatch,
):
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, tools))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    # The wrap-up would ask the answer to finish before the bound is reached.
    monkeypatch.setattr(agent.budgets, "wrap_up_due", lambda *_: None)
    _answer(monkeypatch, [BAD, READ, GOOD])
    # The request with the voided text and the message, then the one after the read.
    first, retry, _, read, _ = sizes
    assert first < retry < read
    answer, events, model = _answer(
        monkeypatch, [BAD, READ, GOOD], assistant_max_context_bytes=(retry + read) // 2
    )
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events)
    # The read ran; the request that would hold its result was never sent.
    assert _model_reads(answer) == ["knowledge.search"]


@pytest.mark.parametrize(
    ("turns", "reads"),
    [
        ([READ, BAD, READ, GOOD], ["knowledge.search"]),
        (
            [BAD, Turn(calls=[(SEARCH, {"query": "store credit"})] * 2), GOOD],
            ["knowledge.search"],
        ),
    ],
    ids=["repeats-a-read", "asks-for-one-read-twice"],
)
def test_a_correction_turn_that_repeats_a_read_is_answered_from_the_first(
    monkeypatch, turns, reads
):
    """A repeat is answered with the earlier call's result and sends nothing, as in any
    turn, so the correction turn goes on to write."""
    answer, events, model = _answer(monkeypatch, turns)
    assert len(model.requests) == len(turns) and _shape(events) == SHAPE
    assert "".join(answer.text) == GOOD
    assert _model_reads(answer) == reads
    assert [c.outcome for c in answer.state.calls].count("repeat") == 1


def test_a_correction_turn_that_writes_beside_its_reads_ends_on_the_first_text(monkeypatch):
    mixed = Turn(text="Let me check the handbook.", calls=[(SEARCH, {"query": "store credit"})])
    answer, events, model = _answer(monkeypatch, [BAD, mixed])
    assert len(model.requests) == 2
    # The sentence streamed, and the second retry voids it.
    assert _shape(events) == ["text", "loom.text_retry", "text", *RESTORED[2:]]
    assert "".join(answer.text) == BAD
    assert [c.verified for c in answer.citations] == [False]
    assert _model_reads(answer) == []


@pytest.mark.parametrize(
    "turn",
    [
        Turn(),
        Turn(calls=[("loom_memory_frobnicate", {"query": "store credit"})]),
        Turn(calls=[(SEARCH, {"query": "store credit", "frobnicate": True})]),
        Turn(calls=[(SEARCH, {"query": "store credit", "namespace": "elsewhere"})]),
    ],
    ids=[
        "writes-nothing",
        "asks-for-a-tool-it-was-not-offered",
        "sends-an-input-outside-the-tool",
        "names-a-namespace-outside-the-set",
    ],
)
def test_a_correction_turn_the_answer_would_refuse_ends_on_the_first_text(monkeypatch, turn):
    answer, events, model = _answer(monkeypatch, [BAD, turn])
    assert len(model.requests) == 2
    _ended_on_the_first_text(answer, events)
    assert _model_reads(answer) == []


def _second_read(answer: dict[str, Any] | Response) -> ToolAnswer:
    """The answer's tools, with the correction turn's read (`READ`) answered by `answer`."""

    def tools(name: str, arguments: dict[str, Any]) -> dict[str, Any] | Response:
        return answer if arguments.get("query") == "refund window" else _tools(name, arguments)

    return tools


def test_a_correction_turn_whose_read_fails_ends_on_the_first_text(monkeypatch):
    failed = _second_read(JSONResponse({}, status_code=500))
    answer, events, _ = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=failed)
    _ended_on_the_first_text(answer, events)


def test_a_bound_a_correction_turn_meets_still_refuses_the_answer(monkeypatch):
    oversized = {"results": [{**HIT, "content": "x" * settings.assistant_max_tool_result_chars}]}
    _, events, _ = _answer(monkeypatch, [BAD, READ, GOOD], tools_answer=_second_read(oversized))
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "result_bound")


def test_a_restored_first_text_is_judged_by_the_reads_its_check_saw(monkeypatch):
    """The correction turn's read returns the document the first text cited unread. The
    restored text's citation stays unread, and its support and record leave that read
    out."""
    credit = "Store credit is instant and never expires on its own."
    later = {**HIT, "source_uri": "handbook/credit.md", "section": "Credit", "content": credit}
    unread = f'Instant [doc:handbook/credit.md § Credit | "{credit}"].'
    tools = _second_read({"results": [later]})
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], descriptors: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, descriptors))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    monkeypatch.setattr(agent.budgets, "wrap_up_due", lambda *_: None)
    _answer(monkeypatch, [unread, READ, GOOD], tools_answer=tools)
    _, retry, _, read, _ = sizes
    answer, events, _ = _answer(
        monkeypatch,
        [unread, READ, GOOD],
        tools_answer=tools,
        assistant_max_context_bytes=(retry + read) // 2,
    )
    assert _shape(events) == RESTORED and "".join(answer.text) == unread
    # The read ran, and returned the cited document.
    assert _model_reads(answer) == ["knowledge.search"]
    assert answer.state.receipts[-1].result["results"] == [later]
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["not_read"])
    assert answer.support == "unsupported"
    home = "acme-handbook"
    ticket = runtime.Ticket(
        "acme", home, "answer-token", 1, "viewer", AnswerSet(home, (home,)), reader_digest="r"
    )
    assert answer_record.finished_answer(ticket, answer).citations == ()


def test_no_correction_turn_runs_when_its_request_would_pass_the_context_bound(monkeypatch):
    sizes: list[int] = []
    size = agent._size

    def measured(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
        sizes.append(size(messages, tools))
        return sizes[-1]

    monkeypatch.setattr(agent, "_size", measured)
    _answer(monkeypatch, [BAD, GOOD])
    # The first request fits, the one with the voided text and the message does not.
    first, grown = sizes[:2]
    answer, events, model = _answer(
        monkeypatch, [BAD, GOOD], assistant_max_context_bytes=(first + grown) // 2
    )
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    assert "".join(answer.text) == BAD
    assert [c.verified for c in answer.citations] == [False]


def test_without_citation_retry_the_first_text_is_checked_and_marked(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD], citation_retry=False)
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert "".join(answer.text) == BAD


def test_a_second_failure_is_marked_after_the_one_correction_turn(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, BAD])
    assert len(model.requests) == 2
    assert _shape(events).count("loom.text_retry") == 1
    (cited,) = answer.citations
    assert (cited.verified, cited.reason) == (False, REASON_TEXT["quote_not_found"])
    assert answer.support == "unsupported"


def test_an_unknown_name_gets_a_correction_turn(monkeypatch):
    async def unknown(text: str, _receipts: Any) -> list[str]:
        return ["memory.frobnicate"] if "memory.frobnicate" in text else []

    monkeypatch.setattr(evidence.citation_names, "unknown_names", unknown)
    answer, _, model = _answer(monkeypatch, [f"Call `memory.frobnicate`. {GOOD}", GOOD])
    correction = model.requests[1][-1]["content"]
    assert f"- `memory.frobnicate`: {corrections.UNKNOWN_NAME_TEXT}" in correction
    assert answer.unknown_names == [] and "".join(answer.text) == GOOD


def test_require_quotes_refuses_an_answer_whose_citation_fails_twice(monkeypatch):
    quoteless = "Five business days [doc:handbook/refunds.md § Refunds]."
    answer, events, model = _answer(monkeypatch, [quoteless, quoteless], require_quotes=True)
    # The rule follows the question, after the system block the provider caches.
    system, question = model.requests[0][:2]
    assert QUOTES_REQUIRED not in system["content"]
    assert question["content"].endswith("\n\n" + QUOTES_REQUIRED)
    correction = model.requests[1][-1]["content"]
    assert REASON_TEXT["quote_required"] in correction
    error = events[-1]["error"]
    assert (error["code"], error["reason"]) == ("ASSISTANT_UPSTREAM_FAILED", "unverified_citation")
    assert answer.citations == []


def test_require_quotes_keeps_an_answer_whose_correction_quotes_its_source(monkeypatch):
    quoteless = "Five business days [doc:handbook/refunds.md § Refunds]."
    answer, events, _ = _answer(monkeypatch, [quoteless, GOOD], require_quotes=True)
    assert _shape(events)[-2:] == ["loom.citations", "[DONE]"]
    assert [c.verified for c in answer.citations] == [True]


def test_no_correction_turn_runs_past_the_step_budget(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD], assistant_max_steps=1)
    assert len(model.requests) == 1 and "loom.text_retry" not in _shape(events)
    assert [c.verified for c in answer.citations] == [False]


def test_both_turns_count_their_tokens_and_their_quote_checks(monkeypatch):
    counted: list[str] = []
    monkeypatch.setattr(metrics, "record_quote_check", counted.append)
    answer, events, _ = _answer(monkeypatch, [BAD, GOOD])
    usage = next(e["usage"] for e in events if isinstance(e, dict) and e.get("usage"))
    assert (usage["prompt_tokens"], usage["completion_tokens"]) == (200, 20)
    assert counted == ["not_found", "found"]


def test_the_correction_message_lists_at_most_its_lines_and_cuts_each_citation():
    long_marker = "[doc:" + "a" * 400 + "]"
    failures = [(f"[doc:guides/{i}.md]", "not_read") for i in range(corrections.MAX_LINES)]
    text = corrections.message([(long_marker, "not_read"), *failures], ["memory.frobnicate"])
    lines = text.splitlines()
    assert lines[0].startswith("Some citations or names in your answer could not be checked.")
    assert lines[0].endswith("a repeated read is refused.")
    unread = corrections.message([(long_marker, "not_read")], [], reads=False).splitlines()[0]
    assert unread.endswith(
        "from what you have read, calling no tool: fix or remove each item below."
    )
    assert lines[1] == f"- {long_marker[: corrections.CITED_CHARS]}: {REASON_TEXT['not_read']}"
    assert len(lines) == 1 + corrections.MAX_LINES + 1 and lines[-1] == "- and 2 more"


def test_every_failure_has_a_fixed_reason():
    assert set(REASON_TEXT) == set(corrections.Failure.__args__)
    assert REASON_TEXT["quote_length"] == "a quote must be 20 to 600 characters"


def _streamed(monkeypatch: pytest.MonkeyPatch) -> list[AskOptions]:
    """Each answer's options, as `runtime.stream` got them."""
    got: list[AskOptions] = []
    real = runtime.stream

    def stream(*args: Any, options: AskOptions = NO_OPTIONS, **kwargs: Any) -> Any:
        got.append(options)
        return real(*args, options=options, **kwargs)

    monkeypatch.setattr(runtime, "stream", stream)
    return got


def test_the_chat_route_reads_the_citation_options_from_its_loom_object(
    client: Any, world: Any, native_model: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _streamed(monkeypatch)
    http, _rows = client
    body = {"messages": QUESTION, "loom": {"citation_retry": False, "require_quotes": True}}
    assert http.post(ROUTE, headers=HEADERS, json=body).status_code == 200
    assert http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION}).status_code == 200
    assert [(o.citation_retry, o.require_quotes) for o in seen] == [(False, True), (True, False)]


def test_assistant_ask_applies_the_citation_options_and_names_neither_ignored(
    auth_off: Any, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _streamed(monkeypatch)
    options = {"citation_retry": False, "require_quotes": True}
    inp = AssistantAskInput(org="acme", namespace=NS, question="Which?", **options)
    asyncio.run(ask.handle_assistant_ask(inp))
    assert [(o.citation_retry, o.require_quotes) for o in seen] == [(False, True)]
    op = OPERATIONS_BY_NAME["assistant.ask"]
    assert ignored_block(op, {"question": "Which?", **options}) == {}
    unknown = ignored_block(op, {"question": "Which?", **options, "quote_mode": "strict"})
    assert unknown["ignored_args"] == ["quote_mode"]

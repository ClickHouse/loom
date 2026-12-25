"""An answer whose citations or names fail their check gets one correction turn: the text
so far is voided on the stream, the model is told each failed item and why, and the
answer it writes again is the one checked and kept. A second failure is marked, or with
`require_quotes` refuses the answer; `citation_retry: false` and a spent step budget skip
the turn."""

from __future__ import annotations

from typing import Any

import pytest

from server.assistant.app import evidence
from server.assistant.app.agent import QUOTES_REQUIRED
from server.assistant.domain import corrections
from server.assistant.domain.corrections import REASON_TEXT
from server.observability import metrics
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer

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
QUESTION = "How long do refunds take?"


def _tools(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    return {"results": [HIT] if name == "loom_knowledge_search" else []}


def _answer(
    monkeypatch: pytest.MonkeyPatch, turns: list[Turn | str], **options: Any
) -> tuple[Any, list[Any], ScriptedModel]:
    scripted: list[ScriptedModel] = []
    answer, events = run_answer(
        monkeypatch,
        QUESTION,
        turns=turns,
        tools_answer=_tools,
        scripted=scripted,
        progress=True,
        **options,
    )
    return answer, events, scripted[0]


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


def _citations(events: list[Any]) -> dict[str, Any]:
    return next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")


def test_a_failed_quote_gets_one_correction_turn_and_the_corrected_text_is_kept(monkeypatch):
    answer, events, model = _answer(monkeypatch, [BAD, GOOD])
    assert _shape(events) == [
        "text",
        "loom.text_retry",
        "text",
        "loom.text_done",
        "loom.citations",
        "[DONE]",
    ]
    assert "".join(answer.text) == GOOD
    (cited,) = _citations(events)["citations"]
    assert (cited["verified"], cited["quote"]) == (True, REFUND)
    assert answer.support == "supported"
    # The second request holds the voided answer and the message naming its failure.
    assert len(model.requests) == 2
    assert QUOTES_REQUIRED not in model.requests[0][0]["content"]
    voided, correction = model.requests[1][-2:]
    assert voided == {"role": "assistant", "content": BAD}
    assert correction["role"] == "user"
    assert correction["content"] == corrections.message([(WRONG_QUOTE, "quote_not_found")], [])
    assert f"- {WRONG_QUOTE}: {REASON_TEXT['quote_not_found']}" in correction["content"]


def test_the_correction_message_carries_no_text_a_read_returned(monkeypatch):
    _, _, model = _answer(monkeypatch, [BAD, GOOD])
    correction = model.requests[1][-1]["content"]
    assert REFUND not in correction and "Store credit" not in correction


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
    assert answer.support == "unsupported" and answer.state.corrections == 1


def test_an_unknown_name_gets_a_correction_turn(monkeypatch):
    async def unknown(text: str) -> list[str]:
        return ["memory.frobnicate"] if "memory.frobnicate" in text else []

    monkeypatch.setattr(evidence.names, "unknown_names", unknown)
    answer, _, model = _answer(monkeypatch, [f"Call `memory.frobnicate`. {GOOD}", GOOD])
    correction = model.requests[1][-1]["content"]
    assert f"- `memory.frobnicate`: {corrections.UNKNOWN_NAME_TEXT}" in correction
    assert answer.unknown_names == [] and "".join(answer.text) == GOOD


def test_require_quotes_refuses_an_answer_whose_citation_fails_twice(monkeypatch):
    quoteless = "Five business days [doc:handbook/refunds.md § Refunds]."
    answer, events, model = _answer(monkeypatch, [quoteless, quoteless], require_quotes=True)
    assert model.requests[0][0]["content"].endswith("\n" + QUOTES_REQUIRED)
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
    assert answer.state.quote_checks == {"not_found": 1, "found": 1}
    assert counted == ["not_found", "found"]


def test_the_correction_message_lists_at_most_its_lines_and_cuts_each_citation():
    long_marker = "[doc:" + "a" * 400 + "]"
    failures = [(f"[doc:guides/{i}.md]", "not_read") for i in range(corrections.MAX_LINES)]
    text = corrections.message([(long_marker, "not_read"), *failures], ["memory.frobnicate"])
    lines = text.splitlines()
    assert lines[0].startswith("Some citations or names in your answer could not be checked.")
    assert lines[1] == f"- {long_marker[: corrections.CITED_CHARS]}: {REASON_TEXT['not_read']}"
    assert len(lines) == 1 + corrections.MAX_LINES + 1 and lines[-1] == "- and 2 more"


def test_every_failure_has_a_fixed_reason():
    assert set(REASON_TEXT) == set(corrections.Failure.__args__)
    assert REASON_TEXT["quote_length"] == "a quote must be 20 to 600 characters"

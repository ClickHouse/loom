"""A single-fact question is one sentence, a list is plural, and citations are one shape."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.app.ask import synthesis
from server.memory.app.ask.question_shapes import is_list_question, is_single_fact_question
from server.memory.app.ask.result import format_answer_citations
from server.memory.app.ask.synthesis import _SHORT_FACT_INSTRUCTION
from server.memory.domain.memory_types import DEFINITION

# A compact [key], or a grounding mark the answer keeps so the grounding field can see it.
_INLINE_MARK = re.compile(r"\[[^\]\s]+\]|\[general knowledge\]|\[inferred\]")

_SINGLE = [
    "Who was the editor of the almanac?",
    "In which region do epidemics occur?",
    "What substance does the body need?",
    "When was the almanac published?",
    "Where is the press?",
]
_LIST = [
    "Which trips did I take this spring?",
    "Where are the jelly factories located?",
    "List the regions",
    "What are all the open issues?",
    "Name every factory",
    "What is the order of the three trips I took, from earliest to latest?",
]
_DETAILED = [
    "How does Deborah describe her snakes?",
    "Why did the deploy fail?",
    "Summarize the deploy",
    "What do we know about the deploy?",
]
# A context clause ends at a comma; the wh-word after it is the question.
_CONTEXT_FACT = [
    "In the narrative of the almanac, which editor signed it?",
    "According to the notes, what substance does the body need?",
    "In the deploy runbook, who is on call?",
    "In the notes, after the deploy, where is the press?",
]
_YES_NO = [
    "Is family history a risk factor for heart disease?",
    "Does the build use a cache?",
    "Are epidemics seasonal?",
    "Do the notes name an owner?",
    "Did the almanac name an editor?",
    "Can the worker retry a failed batch?",
    "Was the almanac published in 1890?",
    "Were the presses in Kent?",
    "Has the deploy finished?",
    "Have we shipped the fix?",
]
_CONTEXT_LIST = [
    "In the narrative of the almanac, which characters die?",
    "According to the notes, what books has Dana read?",
    "In the deploy runbook, list the owners",
    "According to the notes, what are all the open issues?",
]
_YES_NO_LONG = [
    "Does the report compare the two builds?",
    "Does the runbook explain the failure?",
    "Is the cache cold, and why?",
    "Did the run list every failure?",
    "Are all the regions open?",
    "Can you explain how the cache works?",
    "In the notes, why did the deploy fail?",
    "According to the notes, how does the cache work?",
]
_SHORT = [*_SINGLE, *_CONTEXT_FACT, *_YES_NO]
_LONG = [*_LIST, *_CONTEXT_LIST, *_DETAILED, *_YES_NO_LONG]


@pytest.mark.parametrize("question", _SHORT)
def test_a_singular_fact_question_is_not_a_list(question: str) -> None:
    assert is_single_fact_question(question)
    assert not is_list_question(question)


@pytest.mark.parametrize("question", [*_LIST, *_CONTEXT_LIST])
def test_a_plural_or_explicit_list_is_a_list(question: str) -> None:
    assert is_list_question(question)
    assert not is_single_fact_question(question)


@pytest.mark.parametrize("question", [*_DETAILED, *_YES_NO_LONG])
def test_how_why_and_summary_are_not_a_single_fact(question: str) -> None:
    assert not is_single_fact_question(question)


def test_a_later_comma_does_not_move_the_head() -> None:
    question = "Which editor, which characters mention him, signed the almanac?"
    assert is_single_fact_question(question)
    assert not is_list_question(question)


@pytest.mark.parametrize(
    "question",
    [
        "In the notes, which the team wrote, what books has Dana read?",
        "In the narrative of the almanac, which the author wrote, which characters die?",
        "In the chapter where the hero dies, which regions fall?",
    ],
)
def test_a_relative_wh_word_does_not_hide_a_later_list(question: str) -> None:
    assert is_list_question(question)
    assert not is_single_fact_question(question)


def test_a_relative_clause_still_leaves_one_fact() -> None:
    question = "In the notes, which we updated, who is on call?"
    assert is_single_fact_question(question)
    assert not is_list_question(question)


class _RecordingLLM:
    provider = "fake"
    model = "fake-llm"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        self.calls.append((system, user))
        return SimpleNamespace(text="Hase.", model=self.model)


def _hit() -> Any:
    from server.memory.api.models_search import _MemorySearchHit

    return _MemorySearchHit(
        memory_key="almanac_editor",
        memory_type="semantic",
        content_excerpt="Hase edited the almanac",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


async def _system(question: str) -> str:
    llm = _RecordingLLM()
    await synthesis._synthesize(llm, question, [_hit()])
    return llm.calls[-1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("question", _SHORT)
async def test_a_single_fact_question_asks_for_one_sentence(question: str) -> None:
    system = await _system(question)
    assert _SHORT_FACT_INSTRUCTION in system
    assert "one sentence" in system
    assert "Do not restate the question" in system


@pytest.mark.asyncio
@pytest.mark.parametrize("question", _LONG)
async def test_a_list_or_an_explanation_keeps_the_long_instruction(question: str) -> None:
    assert _SHORT_FACT_INSTRUCTION not in await _system(question)


def test_a_window_of_definitions_keeps_the_long_instruction() -> None:
    row = SimpleNamespace(memory_type=DEFINITION, memory_key="definition/active_user")
    assert not synthesis._use_short_fact("what is an active user", None, [row])


def test_inline_markers_are_one_shape() -> None:
    text = (
        "Hase edited it [chunk:chunk-00089:2]. "
        "The factories are in Kent [memory_key: apple_jelly_factories]. "
        "The body needs iron [turn @ 2026-12-31]. "
        "See [summary:week-12] and (#almanac_editor, #week-12) plus #apple_jelly_factories. "
        "Paris is in France [general knowledge]."
    )
    keys = [
        "chunk:chunk-00089:2",
        "apple_jelly_factories",
        "summary:week-12",
        "week-12",
        "almanac_editor",
    ]
    out = format_answer_citations(text, keys, mode="inline")
    assert "[memory_key:" not in out
    assert "[turn @" not in out
    assert "[apple_jelly_factories]" in out
    assert "[chunk:chunk-00089:2]" in out
    assert "[summary:week-12]" in out
    assert "[almanac_editor]" in out
    assert "[general knowledge]" in out
    assert "(#" not in out
    for mark in re.findall(r"\[[^\]]*\]", out):
        assert _INLINE_MARK.fullmatch(mark), mark


def test_a_spaced_summary_marker_cites_the_stored_key() -> None:
    from types import SimpleNamespace

    from server.memory.app.ask.result import _keys_cited

    rows = [
        SimpleNamespace(memory_key="summary:week-12"),
        SimpleNamespace(memory_key="week-12"),
        SimpleNamespace(memory_key="chunk:chunk-00089:2"),
    ]
    assert _keys_cited("The week is [summary: week-12].", rows) == ["summary:week-12"]
    assert _keys_cited("The span is [chunk: chunk-00089: 2].", rows) == ["chunk:chunk-00089:2"]
    out = format_answer_citations(
        "The week is [summary: week-12] and [week-12].",
        ["summary:week-12", "week-12"],
        mode="inline",
    )
    assert out == "The week is [summary:week-12] and [week-12]."


def test_a_summary_key_keeps_its_prefix() -> None:
    text = "The week is in [summary: week-12]."
    out = format_answer_citations(text, ["summary:week-12"], mode="inline")
    assert out == "The week is in [summary:week-12]."


def test_an_answer_that_already_cites_keys_is_unchanged() -> None:
    text = "The editor was Hase [almanac_editor]."
    assert format_answer_citations(text, ["almanac_editor"], mode="inline") == text


def test_citations_none_removes_bracketed_markers() -> None:
    text = "Hase was the editor [memory_key: almanac_editor] [turn @ 2026-12-31]."
    out = format_answer_citations(text, ["almanac_editor"], mode="none")
    assert not re.search(r"\[[^\]]*\]", out)
    assert "Hase was the editor." == out


def test_ask_accepts_inline_or_none_and_defaults_to_inline() -> None:
    base = {"org": "o", "namespace": "ns", "agent": "*", "query": "Who was the editor?"}
    assert MemoryAskInput(**base).citations == "inline"
    assert MemoryAskInput(**base, citations="none").citations == "none"
    with pytest.raises(ValidationError):
        MemoryAskInput(**base, citations="footnotes")


@pytest.mark.asyncio
async def test_ask_none_returns_the_keys_and_no_markers(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app.ask import handler

    async def fake(_input: MemoryAskInput) -> MemoryAskOutput:
        return MemoryAskOutput(
            answer="Hase was the editor [memory_key: almanac_editor].",
            memory_keys=["almanac_editor"],
            source="synthesized",
        )

    monkeypatch.setattr(handler, "_handle_ask", fake)
    out = await handler.handle_memory_ask(
        MemoryAskInput(
            org="o",
            namespace="ns",
            agent="*",
            query="Who was the editor?",
            citations="none",
        )
    )
    assert out.memory_keys == ["almanac_editor"]
    assert "[" not in out.answer
    assert out.answer == "Hase was the editor."

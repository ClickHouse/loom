"""The synthesis sees rendered evidence, not the search page's JSON."""

from __future__ import annotations

from math import ceil
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import answers
from server.code.app.answers_entry import _EXCERPT_CHARS, _HISTORY_NOTE, _MEMORY_NOTE, AskResult
from server.code.app.search import CodeSearchResult
from server.code.domain.units import CodeUnit


def _unit(name: str, body: str, path: str = "") -> CodeUnit:
    return CodeUnit(
        unit_id=name,
        path=path or f"{name}.py",
        kind="function",
        symbol=name,
        start_line=1,
        end_line=2,
        signature="()",
        body=body,
    )


def _text(u: CodeUnit) -> str:
    return f"[{u.path}:1-2] {u.symbol}()\n{u.body[:_EXCERPT_CHARS]}"


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    units: list[CodeUnit],
    *,
    extra: list[CodeUnit] | None = None,
    memory: answers.MemoryContext | None = None,
    history: dict[str, Any] | None = None,
    synthesize: bool = True,
    stop: str = "stop",
) -> tuple[AskResult, str]:
    retrieval = CodeSearchResult(units=units, tokens_returned=991, history=history or {})
    monkeypatch.setattr("server.code.app.search.search", AsyncMock(return_value=retrieval))
    monkeypatch.setattr(answers, "_expand_mechanism", AsyncMock(return_value=extra or []))
    monkeypatch.setattr(
        answers, "_inject_memory_context", AsyncMock(return_value=memory or answers.MemoryContext())
    )
    monkeypatch.setattr(answers, "_memory_context_cacheable", AsyncMock(return_value=True))
    ctx: Any = SimpleNamespace(
        org="org", ns="repo", repo=None, question="How does it work?", model="fake"
    )
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=SimpleNamespace(text="An answer.\nCOVERAGE: full", stop_reason=stop)
        )
    )
    res = await answers._answer_fresh(
        ctx,
        embedder=None,
        llm=llm,
        search_kwargs={"extra_terms": []},
        allow_synthesis=synthesize,
        cache_llm=False,
    )
    return res, llm.complete.await_args.args[1] if llm.complete.await_count else ""


async def test_unlimited_counts_only_the_rendered_window_and_expansions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    units = [_unit(str(i), "line") for i in range(10)]
    units[0] = _unit("config", "x" * (_EXCERPT_CHARS + 500), "config.yaml")
    extra = _unit("extra", "extra text")
    result, prompt = await _run(monkeypatch, units, extra=[extra])
    assert prompt.endswith("\n\n".join(map(_text, [*units[:8], extra])))
    assert result.context_tokens == ceil(len(_text(units[0])) / 2.8) + sum(
        ceil(len("\n\n" + _text(u)) / 4) for u in [*units[1:8], extra]
    )
    assert len(units[0].body) > _EXCERPT_CHARS
    result, prompt = await _run(monkeypatch, units, synthesize=False)
    assert not prompt and result.context_tokens == 0


async def test_refusal_discards_the_evidence_count_but_a_short_answer_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit = _unit("load", "return 3")
    result, prompt = await _run(monkeypatch, [unit], stop="content_filter")
    assert unit.body in prompt
    assert result.abstain and result.abstain_reason == "synthesis_refused"
    assert result.context_tokens == 0
    result, prompt = await _run(monkeypatch, [unit], stop="length")
    assert unit.body in prompt and result.partial
    assert result.context_tokens == ceil(len(_text(unit)) / 4)


async def test_history_and_bound_memory_count_labels_and_bullets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = {"prs": [{"pr_number": 1234, "title": "fix"}]}
    memory = answers.MemoryContext(
        "org",
        "notes",
        (answers.MemoryExcerpt("decision", "why", "included"),),
    )
    records = "- PR #1234 merged — fix"
    context = "- [decision] why"
    budget = ceil(len(records) / 4) + ceil(len(context) / 4)
    result, prompt = await _run(monkeypatch, [], memory=memory, history=history)
    assert prompt.endswith(_HISTORY_NOTE + records + _MEMORY_NOTE + context)
    assert result.context_tokens == budget
    assert result.memory_namespace == "notes" and result.memory_keys == ["included"]
    assert result.memoize


@pytest.mark.parametrize("synthesize", [True, False])
async def test_wire_context_comes_from_synthesis(
    monkeypatch: pytest.MonkeyPatch, synthesize: bool
) -> None:
    from server.code.api.models_search import CodeAskInput
    from server.code.app import ask as handler

    expected = 33 if synthesize else 0
    result = AskResult(retrieval=CodeSearchResult(tokens_returned=777), context_tokens=expected)
    monkeypatch.setattr(answers, "ask", AsyncMock(return_value=result))
    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(handler, "refuse_synthesis", lambda *a: None)
    monkeypatch.setattr(handler, "resolve_code_identity", lambda *a: ("test-org", "test-code"))
    monkeypatch.setattr(handler, "CodeRepo", SimpleNamespace)
    monkeypatch.setattr(handler, "_ask_llm", AsyncMock(return_value=None))
    monkeypatch.setattr(
        handler, "resolve_code_thresholds", AsyncMock(return_value=(0.3, 0.2, 0.62))
    )
    monkeypatch.setattr("server.code.app.common.index_as_of", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="fake")
    )
    monkeypatch.setattr("server.observability.langfuse_scores.record_ask_scores", lambda **kw: None)
    monkeypatch.setattr(handler, "record_code_ask_cache", lambda **k: None)
    monkeypatch.setattr(handler, "schedule_code_trace", lambda **k: None)
    monkeypatch.setattr(handler, "set_code_span_attributes", lambda **k: None)
    out = await handler.handle_code_ask(
        CodeAskInput(question="How is config loaded?", synthesize=synthesize)
    )
    assert out.context_tokens == expected

"""The synthesis sees rendered evidence, not the search page's JSON."""

from __future__ import annotations

from math import ceil
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app import answers, answers_cache
from server.code.app.answers_entry import _EXCERPT_CHARS, _HISTORY_NOTE, _MEMORY_NOTE, AskResult
from server.code.app.search import CodeSearchResult
from server.code.domain.units import CodeUnit, budget_units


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
    budget: int = 0,
    pool: list[CodeUnit] | None = None,
    question: str = "How does it work?",
    bodies: str = "auto",
) -> tuple[AskResult, str]:
    retrieval = CodeSearchResult(
        units=units, pool=pool or [], tokens_returned=991, history=history or {}
    )
    monkeypatch.setattr("server.code.app.search.search", AsyncMock(return_value=retrieval))
    monkeypatch.setattr(answers, "_expand_mechanism", AsyncMock(return_value=extra or []))
    monkeypatch.setattr(
        answers, "_inject_memory_context", AsyncMock(return_value=memory or answers.MemoryContext())
    )
    monkeypatch.setattr(answers, "_memory_context_cacheable", AsyncMock(return_value=True))
    ctx: Any = SimpleNamespace(org="org", ns="repo", repo=None, question=question, model="fake")
    llm = SimpleNamespace(
        complete=AsyncMock(
            return_value=SimpleNamespace(text="An answer.\nCOVERAGE: full", stop_reason=stop)
        )
    )
    res = await answers._answer_fresh(
        ctx,
        embedder=None,
        llm=llm,
        search_kwargs={"extra_terms": [], "token_budget": budget, "bodies": bodies},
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


async def test_skip_an_expansion_that_would_exceed_the_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _unit("read", "source")
    big = _unit("large", "large body" * 300)
    small = _unit("final", "return True")
    expected = ceil(len(_text(first)) / 4) + ceil(len("\n\n" + _text(small)) / 4)
    result, prompt = await _run(monkeypatch, [first], budget=expected, extra=[big, small])
    assert prompt.endswith(_text(first) + "\n\n" + _text(small))
    assert big.path not in prompt
    assert [c["unit_id"] for c in result.citations] == ["read", "final"]
    assert result.shown_paths == ["read.py", "final.py"]
    assert result.context_tokens == expected
    assert result.retrieval and result.retrieval.tokens_returned == 991
    result, prompt = await _run(monkeypatch, [first], budget=expected - 1, extra=[big, small])
    assert prompt.endswith(_text(first)) and result.context_tokens < expected


async def test_history_and_bound_memory_fit_as_whole_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = {"prs": [{"pr_number": 1234, "title": "fix"}]}
    memory = answers.MemoryContext(
        "org",
        "notes",
        (
            answers.MemoryExcerpt("decision", "why", "included"),
            answers.MemoryExcerpt("big", "more" * 100, "excluded"),
        ),
    )
    records = "- PR #1234 merged — fix"
    context = "- [decision] why"
    budget = ceil(len(records) / 4) + ceil(len(context) / 4)
    result, prompt = await _run(monkeypatch, [], budget=budget, memory=memory, history=history)
    assert prompt.endswith(_HISTORY_NOTE + records + _MEMORY_NOTE + context)
    assert result.context_tokens == budget
    assert result.memory_namespace == "notes" and result.memory_keys == ["included"]
    assert result.memoize
    result, prompt = await _run(monkeypatch, [], budget=1, memory=memory, history=history)
    assert result.abstain and result.partial and not result.memoize
    assert not prompt and result.context_tokens == 0


async def test_only_an_identical_ranked_card_can_use_spare_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _unit("load", "def load():\n    return 4")
    cards, _ = budget_units([source], 0, bodies="none")
    assert cards[0].elided
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=30,
        question="How does load() work?",
        extra=[_overflow()],
        pool=[source],
    )
    assert source.body in prompt and result.context_tokens <= 30
    assert cards[0].elided and not cards[0].body
    _, prompt = await _run(
        monkeypatch,
        cards,
        budget=30,
        question="How does load() work?",
        extra=[_overflow()],
        pool=[source],
        bodies="none",
    )
    assert source.body not in prompt
    for change in (
        {"namespace": "different"},
        {"path": "other.py"},
        {"symbol": "other"},
        {"end_line": 3},
        {"unit_id": "other"},
        {"elided": True},
    ):
        foreign = source.model_copy(update=change)
        _, prompt = await _run(
            monkeypatch,
            cards,
            budget=30,
            question="How does load() work?",
            extra=[_overflow()],
            pool=[foreign],
        )
        assert source.body not in prompt


async def test_when_only_cards_fit_anchor_an_expansion_at_a_named_identifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cards, _ = budget_units([_unit("owner", "definition")], 0, bodies="none")
    body = (
        "def large():\n    # unrelated\n"
        + "    do_other_work()\n" * 50
        + "    do_work()\n    return 3\n"
        + "    # notes\n" * 40
    )
    hit = _unit("large", body).model_copy(
        update={"end_line": body.count("\n"), "via": "mechanism_expansion"}
    )
    result, prompt = await _run(
        monkeypatch, cards, budget=30, extra=[hit], question="How is do_work() used?"
    )
    assert "[large.py:53-" in prompt and "    do_work()\n    return 3\n" in prompt
    assert result.context_tokens <= 30 and result.citations[-1]["start_line"] == 53
    assert prompt.endswith("\n") and hit.start_line == 1
    for question in ["Explain the other work", "What about work()?"]:
        _, prompt = await _run(monkeypatch, cards, budget=30, extra=[hit], question=question)
        assert "large.py" not in prompt
    _, prompt = await _run(
        monkeypatch,
        cards,
        budget=30,
        extra=[hit.model_copy(update={"kind": "class_skeleton"})],
        question="How is do_work() used?",
    )
    assert "large.py" not in prompt


async def test_keep_the_savings_on_a_page_with_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    first = _unit("first", "shown")
    second = _unit("second", "would fit")
    cards, _ = budget_units([second], 0, bodies="none")
    result, prompt = await _run(monkeypatch, [first, *cards], budget=100, pool=[first, second])
    assert first.body in prompt and second.body not in prompt
    assert result.context_tokens < 100


def test_only_a_finite_budget_changes_the_cache_scope() -> None:
    from server.code.app.answers_entry import cache_key_for

    scope = {"path_prefix": "lib/"}
    uncapped = cache_key_for(dict(scope, token_budget=0), "model")
    finite = cache_key_for(dict(scope, token_budget=500), "model")
    assert uncapped.scope == '{"path_prefix":"lib/"}'
    assert finite.scope != uncapped.scope
    assert finite.budget_bucket == 1000
    assert (
        finite.scope
        == '{"budget_basis":"rendered","cache_locations_only":false,"path_prefix":"lib/"}'
    )


def _overflow() -> CodeUnit:
    return _unit("oversize", "unrelated " * 100)


async def test_leave_room_unspent_when_all_excerpts_fit(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _unit("locale", "return language")
    hidden = _unit("load", "unrelated settings")
    cards, _ = budget_units([hidden], 0, bodies="none")
    result, prompt = await _run(
        monkeypatch,
        [primary, *cards, *cards],
        pool=[primary, hidden, hidden],
        question="How does load() detect the language?",
        budget=90,
    )
    assert prompt.endswith("\n\n".join(map(_text, [primary, *cards, *cards])))
    assert hidden.body not in prompt
    assert result.context_tokens < 90


async def test_an_overflow_can_show_a_named_declaration_without_repeating_its_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function = _unit("load", "def load():\n    return 4")
    cards, _ = budget_units([function], 0, bodies="none")
    question = "How does load() work?"
    result, prompt = await _run(
        monkeypatch, cards, budget=25, pool=[function], extra=[_overflow()], question=question
    )
    source = f"[load.py:1-2]\n{function.body}"
    assert prompt == f"Code excerpts:\n\n{source}\n\nQuestion: {question}"
    assert result.context_tokens == ceil(len(source) / 4)
    assert result.citations[0]["symbol"] == "load"


async def test_an_explicit_owner_gets_its_own_method_before_a_namesake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unrelated = _unit("lib::File::load", "return file", "lib.py")
    target = _unit("lib::Table::load", "return table", "lib.py")
    pool = [unrelated, target, _unit("preview", "unused")]
    cards, _ = budget_units(pool, 0, bodies="none")
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=80,
        pool=pool,
        extra=[_overflow()],
        question="What does Table.load() return?",
    )
    assert prompt.endswith(_text(target))
    assert unrelated.body not in prompt and "preview" not in prompt
    assert [c["symbol"] for c in result.citations] == [target.symbol]
    assert result.shown_paths == ["lib.py"] and result.context_tokens <= 80


async def test_a_named_factory_keeps_its_callable_in_the_same_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _unit("lib::make_check", "return Check(result)", "lib.py")
    call = _unit("lib::Check::__call__", "return self.result", "lib.py")
    other = _unit("other::Check::__call__", "return 9", "other.py")
    hidden = call.model_copy(
        update={"namespace": "elsewhere", "body": "return 10", "unit_id": "other"}
    )
    pool = [factory, other, hidden, call]
    cards, _ = budget_units(pool, 0, bodies="none")
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=100,
        pool=pool,
        extra=[_overflow()],
        question="What does make_check() give me?",
    )
    assert prompt.endswith(_text(factory) + "\n\n" + _text(call))
    assert "return 10" not in prompt and "return 9" not in prompt
    assert result.context_tokens <= 100


async def test_named_calls_share_space_only_with_relevant_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _unit("load", "return read_data()")
    read = _unit("read_data", "return 3")
    pool = [load, read, _unit("other", "return 9")]
    cards, _ = budget_units(pool, 0, bodies="none")
    for query in ("Does .load() read data?", "How do load() and read_data() differ?"):
        result, prompt = await _run(
            monkeypatch, cards, budget=55, pool=pool, extra=[_overflow()], question=query
        )
        assert prompt.endswith(_text(load) + "\n\n" + _text(read))
        assert result.context_tokens <= 55 and "other" not in prompt
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=15,
        pool=pool,
        extra=[_overflow()],
        question="Does load() read data?",
    )
    assert prompt.endswith(_text(load))
    assert result.context_tokens <= 15


async def test_a_named_function_does_not_displace_authoritative_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load = _unit("load", "return 7")
    cards, _ = budget_units([load], 0, bodies="none")
    history = {"prs": [{"pr_number": 1234, "title": "fixed loading"}]}
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=10,
        pool=[load],
        question="Did #1234 fix load()?",
        history=history,
    )
    assert "PR #1234 merged" in prompt and load.body not in prompt
    assert not result.shown_paths and result.context_tokens <= 10


async def test_a_concrete_match_can_take_an_outlines_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _unit("load_data", "return 7")
    outline = _unit("Reader", "class header " * 4).model_copy(update={"kind": "class_skeleton"})
    pool = [target]
    cards, _ = budget_units(pool, 0, bodies="none")
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=28,
        pool=pool,
        extra=[outline, _overflow()],
        question="How do I load data?",
    )
    assert target.body in prompt and outline.body not in prompt
    assert result.context_tokens <= 28
    result, prompt = await _run(
        monkeypatch,
        cards,
        budget=28,
        pool=pool,
        extra=[outline, _overflow()],
        question="Which reader?",
    )
    assert target.body not in prompt and outline.body in prompt
    assert result.context_tokens <= 28


@pytest.mark.parametrize("with_pool", [True, False])
async def test_even_an_empty_page_must_not_cache_a_budget_miss(
    monkeypatch: pytest.MonkeyPatch, with_pool: bool
) -> None:
    pool = [_unit("load", "return 3")]
    units, _ = budget_units(pool, 1)
    assert not units
    result, prompt = await _run(monkeypatch, units, budget=1, pool=pool if with_pool else [])
    assert result.partial and result.abstain and not result.memoize
    assert result.abstain_reason == "context budget exhausted"
    assert not prompt and result.context_tokens == 0
    cacheable = AsyncMock(return_value=False)
    monkeypatch.setattr("server.code.app.answers_cache._answer_may_be_gone", cacheable)
    ctx: Any = SimpleNamespace(index_head="head")
    await answers_cache._remember(ctx, result, None)
    cacheable.assert_not_awaited()


@pytest.mark.parametrize(
    "symbol",
    ["current::Table::load_data", "pkg.current::Table::load_data", "current::Table.load_data"],
)
async def test_longest_written_owner_wins_even_when_only_the_other_body_fits(
    monkeypatch: pytest.MonkeyPatch, symbol: str
) -> None:
    old = _unit("legacy::Table::load_data", "def load_data(): return 3", "old.py")
    new = _unit(symbol, "def load_data(): return 4", "new.py")
    for target in (new, new.model_copy(update={"body": new.body + " " * 800})):
        pool = [old, target]
        cards, _ = budget_units(pool, 0, bodies="none")
        result, prompt = await _run(
            monkeypatch,
            cards,
            budget=80,
            pool=pool,
            extra=[_overflow()],
            question="What does current.Table.load_data() return?",
        )
        assert old.body not in prompt
        assert (new.body in prompt) == (target is new)
        assert result.context_tokens <= 80


async def test_exact_fit_counts_only_the_header_the_model_sees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    function = _unit("load", "def load():\n    return 4" + " " * 340)
    cards, _ = budget_units([function], 0, bodies="none")
    budget = ceil(len(f"[load.py:1-2]\n{function.body}") / 4)
    for limit in (budget, budget - 1):
        result, prompt = await _run(
            monkeypatch,
            cards,
            budget=limit,
            pool=[function],
            extra=[_overflow()],
            question="What does load() return?",
        )
        assert (function.body in prompt) == (limit == budget)
        assert result.context_tokens <= limit


async def test_a_page_of_pointers_can_show_the_first_short_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _unit("load", "def load():\n    return 4")
    pool = [first, _unit("save", "other implementation")]
    cards, _ = budget_units(pool, 0, bodies="none")
    result, prompt = await _run(monkeypatch, cards, budget=80, pool=pool)
    assert prompt.endswith(_text(first)) and "save" not in prompt
    assert result.context_tokens == ceil(len(_text(first)) / 4)
    assert result.shown_paths == [first.path]
    assert [c["symbol"] for c in result.citations] == ["load"]
    assert all(not card.body for card in cards)
    for question in (
        "List the available functions",
        "Which tests cover them?",
        "How does Table.load() work?",
        "What happens when save() fails?",
        "What happens when .save() fails?",
        "What happens when `.save()` fails?",
        "What happens when '.save()' fails?",
        "Does load().save() fail?",
        "Who calls load()?",
        "Which functions call load()?",
        "Which functions use load()?",
    ):
        _, prompt = await _run(monkeypatch, cards, budget=80, pool=pool, question=question)
        assert prompt.endswith("\n\n".join(map(_text, cards)))


async def test_replacing_pointers_with_a_larger_body_needs_another_matching_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _unit(
        "load", "def load(read_all):\n    return open_store().read() if read_all else None"
    )
    pool = [first, _unit("save", "another implementation")]
    cards, _ = budget_units(pool, 0, bodies="none")
    cost = ceil(len(_text(first)) / 4)
    query = "How does load() handle read_all?"
    result, prompt = await _run(monkeypatch, cards, question=query, budget=cost, pool=pool)
    assert prompt.endswith(_text(first))
    assert result.context_tokens == cost
    variants: list[dict[str, Any]] = [
        dict(question=query, budget=cost - 1),
        dict(question="How does load() work?", budget=cost),
        dict(question="How does load() handle read_one?", budget=cost),
        dict(question=query, budget=cost, bodies="none"),
    ]
    for opts in variants:
        _, prompt = await _run(monkeypatch, cards, pool=pool, **opts)
        assert first.body not in prompt and "save" in prompt


async def test_a_pointer_page_stays_intact_when_it_has_other_evidence_or_a_different_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _unit("load", "return 3")
    other = _unit("save", "not requested")
    pool = [first, other]
    cards, _ = budget_units(pool, 0, bodies="none")
    extra = _unit("extra", "extra source")
    _, prompt = await _run(monkeypatch, cards, budget=80, pool=pool, extra=[extra])
    assert first.body not in prompt and extra.body in prompt
    _, prompt = await _run(monkeypatch, cards, budget=80, pool=pool[::-1])
    assert first.body not in prompt and other.body not in prompt
    tagged = other.model_copy(update={"namespace": "different"})
    cards, _ = budget_units([first, tagged], 0, bodies="none")
    _, prompt = await _run(monkeypatch, cards, budget=80, pool=[first, tagged])
    assert first.body not in prompt


async def test_a_wrapper_cannot_hide_a_method_on_a_different_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = _unit("dispatch", "return File.load()")
    other = _unit("Table::load", "return table")
    pool = [wrapper, other]
    cards, _ = budget_units(pool, 0, bodies="none")
    _, prompt = await _run(
        monkeypatch, cards, budget=80, pool=pool, question="How does Table.load() work?"
    )
    assert prompt.endswith("\n\n".join(map(_text, cards)))


def _location() -> CodeUnit:
    return _unit("load", "").model_copy(
        update={"granularity": "card", "elided": True, "signature": ""}
    )


@pytest.mark.parametrize(
    "question",
    [
        "What happens if load() fails?",
        "How does load handle missing files?",
        "Why is the default empty?",
        "How does find() choose an index?",
        "Both modules define load. What happens when I register both?",
        "Where is load() defined, and what happens when it fails?",
        "What does the file export? How does load() recover from failure?",
        "In what order are callbacks invoked?",
    ],
)
async def test_names_alone_cannot_establish_behavior(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    result, prompt = await _run(monkeypatch, [_location()], question=question, budget=80)
    assert "[load.py:1-2] load" in prompt
    assert result.answer == "An answer." and not result.abstain
    assert result.coverage == "partial" and result.partial and not result.memoize
    assert "only names and locations" in result.note
    assert result.context_tokens > 0
    assert [c["unit_id"] for c in result.citations] == ["load"]
    check = AsyncMock(return_value=False)
    monkeypatch.setattr("server.code.app.answers_cache._answer_may_be_gone", check)
    ctx: Any = SimpleNamespace(index_head="head")
    await answers_cache._remember(ctx, result, None)
    check.assert_not_awaited()


@pytest.mark.parametrize(
    "question",
    [
        "Where is load() defined?",
        "Which file defines load?",
        "What does this module export?",
        "What does this file define?",
        "How do I find the definition of load?",
        "load",
    ],
)
async def test_a_location_answer_is_not_reused_as_an_explanation(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    result, _ = await _run(monkeypatch, [_location()], question=question, budget=80)
    assert result.coverage == "full" and not result.partial
    assert result.note == "The model saw only names and locations."
    assert not result.memoize


async def test_location_check_uses_only_the_final_automatic_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loc = _location()
    variants: list[dict[str, Any]] = [
        {"budget": 0},
        {"budget": 80, "bodies": "none"},
        {"budget": 80, "history": {"prs": [{"pr_number": 1234, "title": "fix"}]}},
        {"budget": 80, "extra": [_unit("helper", "return 9")]},
        {
            "budget": 80,
            "memory": answers.MemoryContext(
                "org", "notes", (answers.MemoryExcerpt("decision", "why", "included"),)
            ),
        },
    ]
    for kw in variants:
        result, _ = await _run(monkeypatch, [loc], **kw)
        assert result.coverage == "full" and not result.partial and result.memoize
    signature = loc.model_copy(update={"signature": "(path)"})
    result, _ = await _run(monkeypatch, [loc, signature], budget=80)
    assert result.coverage == "full" and result.memoize
    result, _ = await _run(monkeypatch, [loc], budget=80, stop="content_filter")
    assert result.abstain and result.coverage == "none"
    assert "only names and locations" not in result.note


def _ranked_method(name: str, body: str, path: str = "jobs.py") -> CodeUnit:
    return _unit(name, body, path).model_copy(
        update={"lexical_rank": 4, "vector_rank": 2, "via": "both"}
    )


_PAIR_QUESTION = "How do Queue.submit() and Queue.drain() handle jobs?"


async def test_named_siblings_can_replace_a_fitting_page_of_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [
        _ranked_method("Queue::submit", "def submit(self, job): self.jobs.add(job)"),
        _ranked_method("Queue::drain", "def drain(self): return list(self.jobs)"),
        _unit("other", "unused"),
    ]
    cards, _ = budget_units(pool, 0, bodies="none")
    text = "\n\n".join(map(_text, pool[:2]))
    cost = ceil(len(_text(pool[0])) / 4) + ceil(len("\n\n" + _text(pool[1])) / 4)
    result, prompt = await _run(monkeypatch, cards, question=_PAIR_QUESTION, budget=cost, pool=pool)
    assert prompt.endswith(text) and result.context_tokens == cost
    assert result.retrieval is not None
    assert result.retrieval.units == cards and all(u.elided for u in cards)
    assert [c["unit_id"] for c in result.citations] == [u.unit_id for u in pool[:2]]
    _, prompt = await _run(monkeypatch, cards, question=_PAIR_QUESTION, budget=cost - 1, pool=pool)
    assert prompt.endswith("\n\n".join(map(_text, cards)))


@pytest.mark.parametrize(
    ("first", "body", "second", "question", "recover"),
    [
        (
            "Queue::submit",
            "self.jobs.add(job)",
            "Queue::drain",
            "How does submit() handle drain?",
            True,
        ),
        (
            "Queue::submit",
            "self.log(job)",
            "Queue::drain",
            "How does submit() handle drain?",
            False,
        ),
        ("Queue::submit", "self.jobs()", "Queue::drain", "How does submit() handle drain?", False),
        ("queue", "return Worker(job)", "Worker::__call__", "How does queue() dispatch?", True),
        ("queue", "# return Worker(job)", "Worker::__call__", "How does queue() dispatch?", False),
        (
            "queue",
            "return Worker(job)",
            "Other::Worker::__call__",
            "How does queue() dispatch?",
            False,
        ),
    ],
)
async def test_implied_companions_need_shared_state_or_a_returned_callable(
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    body: str,
    second: str,
    question: str,
    recover: bool,
) -> None:
    pool = [_ranked_method(first, body), _ranked_method(second, "return self.jobs.pop()")]
    cards, _ = budget_units(pool, 0, bodies="none")
    _, prompt = await _run(monkeypatch, cards, question=question, budget=200, pool=pool)
    assert prompt.endswith("\n\n".join(map(_text, pool if recover else cards)))


@pytest.mark.parametrize(
    "question",
    [
        "Where are Queue.submit() and Queue.drain() defined?",
        "How do Queue.submit() and Queue.drain() affect Scheduler.start()?",
        "How do Queue.submit() and Other.drain() handle jobs?",
        "How do callers of Queue.submit() and Queue.drain() handle jobs?",
        "How do Queue.submit() and Queue.drain() behave in tests?",
    ],
)
async def test_a_named_pair_does_not_replace_requested_evidence(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    pool = [_ranked_method("Queue::submit", "add(job)"), _ranked_method("Queue::drain", "pop(job)")]
    cards, _ = budget_units(pool, 0, bodies="none")
    _, prompt = await _run(monkeypatch, cards, question=question, budget=200, pool=pool)
    assert prompt.endswith("\n\n".join(map(_text, cards)))


async def test_restoring_a_pair_requires_two_unambiguous_hits_from_both_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _ranked_method("Queue::submit", "add(job)")
    other = _ranked_method("Queue::drain", "pop(job)")
    for update in (
        {"vector_rank": 0, "via": "lexical"},
        {"lexical_rank": 0, "via": "vector"},
        {"namespace": "other"},
        {"path": "other.py"},
        {"symbol": "Other::drain"},
    ):
        pool = [first, other.model_copy(update=update)]
        cards, _ = budget_units(pool, 0, bodies="none")
        _, prompt = await _run(monkeypatch, cards, question=_PAIR_QUESTION, budget=200, pool=pool)
        assert prompt.endswith("\n\n".join(map(_text, cards)))
    pool = [first, other, _ranked_method("Queue::drain", "pop_all()", "other.py")]
    cards, _ = budget_units(pool, 0, bodies="none")
    _, prompt = await _run(monkeypatch, cards, question=_PAIR_QUESTION, budget=200, pool=pool)
    assert prompt.endswith("\n\n".join(map(_text, cards)))


async def test_pair_recovery_keeps_explicit_body_modes_and_background_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = [_ranked_method("Queue::submit", "add(job)"), _ranked_method("Queue::drain", "pop(job)")]
    cards, _ = budget_units(pool, 0, bodies="none")
    variants: list[dict[str, Any]] = [
        {"budget": 0},
        {"budget": 200, "bodies": "none"},
        {"budget": 200, "history": {"prs": [{"pr_number": 1234, "title": "fix"}]}},
        {
            "budget": 200,
            "memory": answers.MemoryContext(
                "org", "notes", (answers.MemoryExcerpt("decision", "why", "included"),)
            ),
        },
    ]
    for kw in variants:
        _, prompt = await _run(monkeypatch, cards, question=_PAIR_QUESTION, pool=pool, **kw)
        assert "\n\n".join(map(_text, cards)) in prompt


async def test_a_test_group_does_not_count_as_a_competing_function(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submit = _ranked_method("Queue::submit", "add(job)")
    drain = _ranked_method("Queue::drain", "pop(job)")
    suite = _unit("suite::drain", "tests").model_copy(update={"kind": "class_skeleton"})
    pool = [submit, drain, suite]
    cards, _ = budget_units(pool, 0, bodies="none")
    cards[0] = submit
    _, prompt = await _run(
        monkeypatch,
        cards,
        question="How do submit() and drain() handle jobs?",
        budget=200,
        pool=pool,
        extra=[_unit("helper", "unrelated")],
    )
    assert prompt.endswith("\n\n".join(map(_text, pool[:2])))


@pytest.mark.parametrize("expanded", [False, True])
async def test_a_visible_helper_keeps_the_deciding_condition(
    monkeypatch: pytest.MonkeyPatch, expanded: bool
) -> None:
    pool = [
        _ranked_method("Queue::submit", "return self.retry_policy(job)"),
        _ranked_method("Queue::drain", "return retry_policy(job)"),
    ]
    helper = _unit("retry_policy", "return job.attempt < 3")
    cards, _ = budget_units(pool, 0, bodies="none")
    if not expanded:
        pool.append(helper)
        cards.append(helper)
    _, prompt = await _run(
        monkeypatch,
        cards,
        question="How do Queue.submit() and Queue.drain() decide the retry policy?",
        budget=200,
        pool=pool,
        extra=[helper] if expanded else [],
    )
    assert prompt.endswith("\n\n".join(map(_text, [*cards[:2], helper])))


@pytest.mark.parametrize("qualified", [False, True])
async def test_an_expanded_definition_can_make_the_pair_ambiguous(
    monkeypatch: pytest.MonkeyPatch, qualified: bool
) -> None:
    pool = [
        _ranked_method("Queue::submit_job", "add(job)"),
        _ranked_method("Queue::drain_jobs", "pop(job)"),
    ]
    cards, _ = budget_units(pool, 0, bodies="none")
    other = _unit(
        "Queue::drain_jobs" if qualified else "Other::drain_jobs", "raise Error()", "other.py"
    )
    method = "Queue.drain_jobs" if qualified else "drain_jobs"
    _, prompt = await _run(
        monkeypatch,
        cards,
        question=f"How do Queue.submit_job() and {method}() handle errors?",
        budget=200,
        pool=pool,
        extra=[other],
    )
    assert prompt.endswith("\n\n".join(map(_text, [*cards, other])))


@pytest.mark.parametrize("receiver", ["", "self.backend.", "super().", "backend->", "Backend::"])
async def test_a_wrapper_can_call_a_visible_method_with_the_same_name(
    monkeypatch: pytest.MonkeyPatch, receiver: str
) -> None:
    pool = [
        _ranked_method("Queue::submit", f"def submit(self, job): return {receiver}submit(job)"),
        _ranked_method("Queue::drain", "self.jobs.clear()"),
    ]
    cards, _ = budget_units(pool, 0, bodies="none")
    delegate = _unit(
        "Backend::submit" if receiver else "submit", "return job.accepted", "backend.py"
    )
    _, prompt = await _run(
        monkeypatch,
        cards,
        question=_PAIR_QUESTION,
        budget=200,
        pool=pool,
        extra=[delegate],
    )
    assert prompt.endswith("\n\n".join(map(_text, [*cards, delegate])))


_FIELD_REQUEST = "When Queue.take() sees self.next_item, what gets returned?"


def _take_method() -> CodeUnit:
    return _ranked_method("lib::Queue::take", "def take(self):\n    return self.next_item")


async def test_a_qualified_method_keeps_its_owner_for_a_field_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _take_method()
    cards, _ = budget_units([method], 0, bodies="none")
    cost = ceil(len(_text(method)) / 4)
    for extra in ([], [_overflow()]):
        result, prompt = await _run(
            monkeypatch, cards, budget=cost, pool=[method], extra=extra, question=_FIELD_REQUEST
        )
        assert prompt == f"Question: {_FIELD_REQUEST}\n\nCode excerpts:\n\n{_text(method)}"
        assert result.context_tokens == cost
        assert [c["unit_id"] for c in result.citations] == [method.unit_id]
        assert result.retrieval and result.retrieval.units == cards and cards[0].elided


async def test_a_receiver_field_keeps_its_visible_helper_within_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _ranked_method(
        "Queue::Take", "func (q *Queue) Take() Item {\n return q.clean(q.nextItem) }", "queue.go"
    )
    helper = _ranked_method(
        "Queue::clean", "func (q *Queue) clean(i Item) Item {\n return i }", "queue.go"
    )
    pool = [method, helper, _unit("noise", "unused")]
    cards, _ = budget_units(pool, 0, bodies="none")
    cards[1] = helper
    question = "With q.nextItem set, what does Queue.Take() return?"
    result, prompt = await _run(monkeypatch, cards, budget=200, pool=pool, question=question)
    assert prompt.endswith(_text(method) + "\n\n" + _text(helper))
    assert [c["symbol"] for c in result.citations] == [method.symbol, helper.symbol]
    smaller, prompt = await _run(
        monkeypatch, cards, budget=result.context_tokens - 1, pool=pool, question=question
    )
    assert prompt.endswith("\n\n".join(map(_text, cards)))
    assert smaller.context_tokens < result.context_tokens
    _, prompt = await _run(
        monkeypatch,
        cards,
        budget=200,
        pool=pool,
        question=question.replace("q.nextItem", "other.nextItem"),
    )
    assert method.body not in prompt


@pytest.mark.parametrize("ranks,expected", [((1, 1), True), ((1, 3), False), ((0, 1), False)])
async def test_a_later_field_owner_needs_first_place_in_both_searches(
    monkeypatch: pytest.MonkeyPatch, ranks: tuple[int, int], expected: bool
) -> None:
    method = _ranked_method(
        "lib::Task::Task.start", "void start() {\n this.hasStarted = true; }", "Task.java"
    ).model_copy(update={"lexical_rank": ranks[0], "vector_rank": ranks[1]})
    pool = [_unit("Task", "summary").model_copy(update={"kind": "class_skeleton"}), method]
    cards, _ = budget_units(pool, 0, bodies="none")
    _, prompt = await _run(
        monkeypatch,
        cards,
        budget=200,
        pool=pool,
        question="What does Task.start() do to this.hasStarted?",
    )
    assert (method.body in prompt) is expected


@pytest.mark.parametrize(
    "body",
    [
        "def take(self):\n    return self.next_item()",
        "def take(self):\n    return self.next_item_count",
        "def take(self):\n    return other.next_item",
        "def take(self):\n    return other.self.next_item",
        "def take(self):\n    return 'self.next_item'",
        "def take(self):\n    return 3 # self.next_item",
        "self.next_item\ndef take(self):\n    return 4",
    ],
)
async def test_a_field_name_alone_cannot_displace_visible_source(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    method = _take_method().model_copy(update={"body": body})
    cards, _ = budget_units([method], 0, bodies="none")
    other = _unit("load", "return 42")
    _, prompt = await _run(
        monkeypatch, cards, budget=200, pool=[method], extra=[other], question=_FIELD_REQUEST
    )
    assert prompt.endswith(_text(cards[0]) + "\n\n" + _text(other))
    assert method.body not in prompt


@pytest.mark.parametrize(
    "question",
    [
        "Where does Queue.take() use self.next_item?",
        "How do callers of Queue.take() change self.next_item?",
        "What does Queue.take() do to self.next_item in tests?",
        "How does Queue.take() update self.next_item and self.next_id?",
        "Does Worker.take() read self.next_item?",
    ],
)
async def test_a_field_does_not_override_the_requested_evidence(
    monkeypatch: pytest.MonkeyPatch, question: str
) -> None:
    method = _take_method()
    cards, _ = budget_units([method], 0, bodies="none")
    _, prompt = await _run(monkeypatch, cards, budget=200, pool=[method], question=question)
    assert prompt.endswith(_text(cards[0]))


async def test_keep_a_competing_accessor_an_outline_or_another_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _take_method().model_copy(
        update={"body": "def take(self):\n    return self.clean(self.next_item)"}
    )
    cards, _ = budget_units([method], 0, bodies="none")
    for extra in (
        _ranked_method("Queue::peek", "def peek(self):\n    return self.next_item"),
        _ranked_method("Queue::clean", "def clean(self, item):\n    ...").model_copy(
            update={"kind": "class_skeleton"}
        ),
        _ranked_method("Queue::take", "def take(self):\n    return 1", "other.py"),
        _ranked_method("other", "unused").model_copy(update={"namespace": "another"}),
    ):
        _, prompt = await _run(
            monkeypatch, cards, budget=200, pool=[method], question=_FIELD_REQUEST, extra=[extra]
        )
        assert method.body not in prompt and extra.body in prompt


async def test_a_declared_receiver_keeps_the_compact_overflow_layout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _ranked_method(
        "Queue::Reset", "func (q *Queue) Reset() {\n q.nextItem = nil }", "queue.go"
    )
    cards, _ = budget_units([method], 0, bodies="none")
    question = "When Queue.Reset() runs, what happens to q.nextItem?"
    result, prompt = await _run(
        monkeypatch, cards, budget=100, pool=[method], extra=[_overflow()], question=question
    )
    source = f"[{method.pointer}]\n{method.body}"
    assert prompt == f"Code excerpts:\n\n{source}\n\nQuestion: {question}"
    assert result.citations[0]["symbol"] == method.symbol


async def test_a_member_question_still_requires_the_same_ranked_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _take_method()
    unrelated = _unit("load", "return 6")
    for updates in (
        {"lexical_rank": 0},
        {"vector_rank": 0},
        {"namespace": "elsewhere"},
        {"unit_id": "moved"},
    ):
        candidate = method.model_copy(update=updates)
        cards, _ = budget_units([method if "unit_id" in updates else candidate], 0, bodies="none")
        _, prompt = await _run(
            monkeypatch,
            cards,
            budget=200,
            pool=[candidate],
            extra=[unrelated],
            question=_FIELD_REQUEST,
        )
        assert prompt.endswith(_text(cards[0]) + "\n\n" + _text(unrelated))


async def test_a_field_cannot_replace_explicit_or_background_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _take_method()
    cards, _ = budget_units([method], 0, bodies="none")
    other = _unit("load", "return 7")
    variants: list[dict[str, Any]] = [
        {"budget": 0},
        {"budget": 200, "bodies": "none"},
        {"budget": 200, "history": {"prs": [{"pr_number": 1234, "title": "fix"}]}},
        {
            "budget": 200,
            "memory": answers.MemoryContext(
                "org", "notes", (answers.MemoryExcerpt("decision", "why", "included"),)
            ),
        },
    ]
    for kw in variants:
        _, prompt = await _run(
            monkeypatch, cards, pool=[method], extra=[other], question=_FIELD_REQUEST, **kw
        )
        assert method.body not in prompt and other.body in prompt


@pytest.mark.parametrize("member", ["self.next_item()", "next_item()", "self.next_item"])
async def test_a_callback_or_property_keeps_its_own_implementation(
    monkeypatch: pytest.MonkeyPatch, member: str
) -> None:
    take = _ranked_method("Queue::take", "def take(self):\n return map(self.next_item, self.jobs)")
    callback = _ranked_method("Queue::next_item", "def next_item(self, job):\n return job.run()")
    pool = [take, callback]
    cards, _ = budget_units(pool, 0, bodies="none")
    question = f"How do Queue.take() and {member} transform jobs?"
    _, prompt = await _run(monkeypatch, cards, budget=200, pool=pool, question=question)
    assert prompt.endswith(_text(take) + "\n\n" + _text(callback))


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("queue.py", "def take[T](self, x: T):\n return self.backend.take(self.next_item, x)"),
        ("queue.rs", "fn take<'a>(&self, x: &'a Item) {\n self.backend.take(self.next_item, x) }"),
    ],
)
async def test_a_generic_method_keeps_a_visible_delegate_with_the_same_name(
    monkeypatch: pytest.MonkeyPatch, path: str, body: str
) -> None:
    method = _ranked_method("Queue::take", body, path)
    delegate = _ranked_method("Backend::take", "return 10", path)
    cards, _ = budget_units([method], 0, bodies="none")
    _, prompt = await _run(
        monkeypatch, cards, budget=200, pool=[method], extra=[delegate], question=_FIELD_REQUEST
    )
    assert prompt.endswith(_text(method) + "\n\n" + _text(delegate))


@pytest.mark.parametrize(
    ("receiver", "path"), [("q", "reset.go"), ("s", "queue.go"), ("s", "reset.go")]
)
async def test_a_field_initializer_can_use_another_receiver_or_file(
    monkeypatch: pytest.MonkeyPatch, receiver: str, path: str
) -> None:
    method = _ranked_method(
        "Queue::Take", "func (q *Queue) Take() Item {\n return q.nextItem }", "queue.go"
    )
    init = _ranked_method(
        "Queue::Reset",
        f"func ({receiver} *Queue) Reset() {{\n {receiver}.nextItem = fallback }}",
        path,
    )
    cards, _ = budget_units([method], 0, bodies="none")
    question = "How does Queue.Take() read q.nextItem and how is it initialized?"
    _, prompt = await _run(
        monkeypatch, cards, budget=200, pool=[method], extra=[init], question=question
    )
    assert prompt.endswith(_text(cards[0]) + "\n\n" + _text(init))


async def test_a_docstring_cannot_supply_the_only_field_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = 'def take(self):\n    """Previously read:\n    self.next_item\n    """\n    return 0'
    method = _take_method().model_copy(update={"body": source, "end_line": 5})
    cards, _ = budget_units([method], 0, bodies="none")
    visible = _unit("load", "return 7")
    _, prompt = await _run(
        monkeypatch, cards, budget=200, pool=[method], extra=[visible], question=_FIELD_REQUEST
    )
    assert visible.body in prompt and source not in prompt


@pytest.mark.parametrize(
    "header,path", [("take(): Item {", "queue.ts"), ("public Item take() {", "Queue.java")]
)
async def test_a_method_declaration_does_not_call_another_owners_method(
    monkeypatch: pytest.MonkeyPatch, header: str, path: str
) -> None:
    target = _ranked_method("jobs::Queue::take", header + "\n return this.nextItem; }", path)
    unrelated = _ranked_method(
        "jobs::Worker::take", header + "\n return this.nextItem; }", "other/" + path
    )
    outline = _ranked_method("jobs::Contract::take", "take(): Item;", path).model_copy(
        update={"kind": "class_skeleton"}
    )
    cards, _ = budget_units([target], 0, bodies="none")
    result, prompt = await _run(
        monkeypatch,
        cards,
        extra=[unrelated, outline],
        pool=[target],
        budget=200,
        question="What does Queue.take() do to this.nextItem?",
    )
    assert prompt.endswith(_text(target))
    assert [c["unit_id"] for c in result.citations] == [target.unit_id]


async def test_a_method_keeps_calls_inside_its_parameter_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _ranked_method(
        "Queue::take", "take(i = fallback()) {\n return this.nextItem ?? i; }", "queue.ts"
    )
    helper = _ranked_method("fallback", "function fallback() {\n return 3; }", "utils.ts")
    cards, _ = budget_units([method], 0, bodies="none")
    _, prompt = await _run(
        monkeypatch,
        cards,
        extra=[helper],
        pool=[method],
        budget=200,
        question="How does Queue.take() handle this.nextItem?",
    )
    assert prompt.endswith(_text(method) + "\n\n" + _text(helper))


async def test_a_docstring_does_not_hide_default_argument_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    method = _take_method().model_copy(
        update={
            "body": 'def take(self, x=fallback()):\n    """Use the default for missing items."""\n    return self.next_item or x',
            "end_line": 3,
        }
    )
    helper = _unit("fallback", "return 42")
    cards, _ = budget_units([method], 0, bodies="none")
    result, prompt = await _run(
        monkeypatch, cards, extra=[helper], pool=[method], budget=200, question=_FIELD_REQUEST
    )
    assert method.body in prompt and prompt.endswith(_text(helper))
    assert [c["unit_id"] for c in result.citations] == [method.unit_id, helper.unit_id]


@pytest.mark.parametrize("path", ["queue.go", "constructors.go"])
async def test_a_keyed_struct_literal_can_supply_the_requested_initial_value(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    method = _ranked_method(
        "Queue::Take", "func (q *Queue) Take() Item {\n return q.nextItem }", "queue.go"
    )
    init = _ranked_method(
        "NewQueue", "func NewQueue() *Queue {\n return &Queue{nextItem: fallback} }", path
    )
    cards, _ = budget_units([method], 0, bodies="none")
    question = "How does Queue.Take() read q.nextItem and how is it initialized?"
    _, prompt = await _run(
        monkeypatch, cards, extra=[init], pool=[method], budget=200, question=question
    )
    assert prompt.endswith(_text(cards[0]) + "\n\n" + _text(init))

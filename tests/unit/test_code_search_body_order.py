"""A source budget can fit a later named function without moving its result."""

from __future__ import annotations

from typing import Any, cast

import pytest

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import search_fanout, search_memo
from server.code.app.search import search
from server.code.app.search.function_question import called_body
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row


class _Steps(ChunkRepo):
    rows = (
        {
            **chunk_row("first", "src/flow.py", "src.flow::build", 1, lex_score=9, distance=0.1),
            "content": "def build(value):\n"
            + "    value = transform(value)\n" * 24
            + "    return value\n",
            "end_line": 27,
        },
        {
            **chunk_row("call", "src/ops.py", "src.ops::compose", 3, lex_score=7, distance=0.3),
            "content": "def compose(first, last):\n    def together(value):\n        return last(first(value))\n    return together\n",
            "end_line": 6,
        },
    )

    async def pr_corpus_stats(
        self, org: str, ns: str, tokens: list[str], **kw: Any
    ) -> tuple[list[int], int]:
        return [0] * len(tokens), 0

    async def symbols_named(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []

    async def definition_chunks(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return []


async def _find(query: str, **options: Any) -> tuple[list[CodeUnit], list[CodeUnit], int]:
    result = await search(
        cast(Any, _Steps()),
        "acme",
        "code-flow",
        query=query,
        top_k=options.pop("top_k", 2),
        embedding_model="steps",
        embedder=Embedder(),
        rerank_endpoint="none",
        **options,
    )
    return result.units, result.pool, result.tokens_returned


async def test_a_short_body_frees_space_for_a_result_that_almost_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    first, call = _Steps.rows
    tiny = {
        **chunk_row("tiny", "src/sub.py", "src.sub::idle", 1, lex_score=8, distance=0.2),
        "content": "def idle(): pass\n",
        "end_line": 1,
    }
    monkeypatch.setattr(_Steps, "rows", (first, tiny, call))
    query = "What does ops.compose(clean, save) pass to the last function?"
    full, pool, cap = await _find(query, top_k=3, token_budget=0)
    assert [u.unit_id for u in full] == ["first", "tiny", "call"]
    assert budget_units(full, cap)[0] == full
    assert await _find(query, top_k=3, token_budget=cap) == (full, pool, cap)


@pytest.mark.parametrize(
    "query",
    [
        "What does ops.compose(clean, save) pass to the last function in the pipeline?",
        "What does library.ops.compose(clean, save) pass to the last function in the pipeline?",
        "What return value does ops.compose(clean, save) produce?",
        "Which return type does ops.compose(clean, save) use?",
        "Which routes does ops.compose(clean, save) handle?",
        "Which routes should ops.compose(clean, save) handle?",
        "Which routes in the app does ops.compose(clean, save) handle?",
        "What passes through ops.compose(clean, save) unchanged?",
        "What returns from ops.compose(clean, save)?",
        "Does ops.compose(clean, save) take a value and return it unchanged?",
        "Does ops.compose(clean, save) wrap it if I supply a handler?",
        "What happens if I pass None to ops.compose(clean, save)?",
        "What happens if we pass a null handler to ops.compose(clean, save)?",
        "What happens if I return ops.compose(clean, save) directly?",
        "What happens if I directly return ops.compose(clean, save)?",
        "I pass in a callable to ops.compose(clean, save). Does it wrap it?",
    ],
)
async def test_the_named_call_keeps_its_body_without_spending_another_place(
    monkeypatch: pytest.MonkeyPatch, query: str
) -> None:
    # Hold the two legs' order fixed while measuring what fits on that page.
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    page, pool, _ = await _find(query, token_budget=0)
    assert [u.unit_id for u in page] == ["first", "call"]
    cards, _ = budget_units(page, 0, bodies="none")
    budget = estimate_unit_tokens(page[0]) + estimate_unit_tokens(cards[1])
    before, _ = budget_units(page, budget)
    assert before == [page[0], cards[1]]
    after, continuation, cost = await _find(query, token_budget=budget)
    assert after == [cards[0], page[1]]
    assert [u.unit_id for u in continuation] == [u.unit_id for u in pool]
    assert cost == sum(map(estimate_unit_tokens, after)) <= budget


@pytest.mark.parametrize(
    ("path", "symbol"),
    [
        ("src/library/ops.py", "src.library.ops::compose"),
        ("src/library/ops.py", "src.library.ops::sibling"),
        ("src/library/ops/__init__.py", "src.library.ops.__init__::compose"),
        ("library/ops/__init__.py", ""),
        ("src/library/ops.py", ""),
    ],
)
async def test_a_better_module_below_the_page_can_disprove_a_reexport(
    monkeypatch: pytest.MonkeyPatch, path: str, symbol: str
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    other = chunk_row("other", path, symbol, 20, lex_score=1, distance=0.5)
    if not symbol:
        other["kind"] = "file_header"
    monkeypatch.setattr(_Steps, "rows", (*_Steps.rows, other))
    query = "What does library.ops.compose(clean, save) pass to the last function?"
    page, pool, _ = await _find(query, token_budget=0)
    assert [r.unit_id for r in pool] == ["first", "call", "other"]
    cards, _ = budget_units(page, 0, bodies="none")
    cap = estimate_unit_tokens(page[0]) + estimate_unit_tokens(cards[1])
    limited, again, _ = await _find(query, token_budget=cap)
    assert limited == [page[0], cards[1]]
    assert again == pool


def _body(symbol: str, *, kind: str = "function", path: str = "src/flow.ts") -> CodeUnit:
    return CodeUnit(
        symbol=symbol,
        kind=kind,
        body="  work(value);\n" * 18,
        path=path,
        start_line=1,
        end_line=18,
    )


def test_a_short_body_returns_its_space_before_an_outline_can_take_it() -> None:
    rows = [
        _body("src.flow::build", path="src/flow.py"),
        _body("src.sub::idle", path="src/sub.py"),
        _body("src.ops::compose", path="src/ops.py"),
        _body("src.flow::Runner", kind="class_skeleton", path="src/flow.py"),
    ]
    rows[1].body, rows[1].end_line = "def idle(): pass\n", 1
    rows[3].body = "class Runner:\n" + "".join(f"    def step_{i}(self): ...\n" for i in range(5))
    rows[3].end_line = 6
    cards, _ = budget_units(rows, 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*rows[:3], cards[3]]))
    chosen = called_body("What does ops.compose(x) do?", rows)
    assert chosen == 2
    expected = [*rows[:3], cards[3]]
    assert budget_units(rows, cap)[0] == expected
    assert budget_units(rows, cap, preferred_body=chosen)[0] == expected


def test_the_named_body_can_depend_on_space_from_a_later_short_body() -> None:
    rows = [
        _body("src.flow::build", path="src/flow.py"),
        _body("src.ops::compose", path="src/ops.py"),
        _body("src.sub::idle", path="src/sub.py"),
    ]
    rows[2].body, rows[2].end_line = "def idle(): pass\n", 1
    cards, _ = budget_units(rows, 0, bodies="none")
    expected = [cards[0], *rows[1:]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert budget_units(rows, cap)[0] != expected
    assert budget_units(rows, cap, preferred_body=1) == (expected, cap)


def test_a_called_method_and_the_code_it_uses_fit_before_class_outlines() -> None:
    rows = [
        _body("flow::Runner", kind="class_skeleton"),
        _body("flow::Runner::compile"),
        _body("spec::compile", kind="class_skeleton", path="test/runner.ts"),
        _body("options::options", path="src/options.ts"),
    ]
    rows[1].body = "compile(value) {\n    return this.options.compile(value);\n}\n"
    rows[1].end_line = 3
    query = "I run Runner.compile(x). In my test a value is missing. What will the code return?"
    chosen = called_body(query, rows)
    assert chosen == 1
    cards, _ = budget_units(rows, 0, bodies="none")
    budget = sum(map(estimate_unit_tokens, [cards[0], rows[1], cards[2], rows[3]]))
    out, cost = budget_units(rows, budget, preferred_body=chosen)
    assert out == [cards[0], rows[1], cards[2], rows[3]]
    assert cost == budget


@pytest.mark.parametrize(
    "query",
    [
        "Find the definition of ops.compose(x) and explain how it works.",
        "Which files call ops.compose(x)?",
        "How does ops.compose(x) interact with ops.build(x)?",
        "How does ops.compose(x) compare to other.compose(y)?",
        "How does other.compose handle ops.compose(x)?",
        "How does ops.compose(x) compare to compose(y)?",
        "What does ops.compose(ops.compose(x)) return?",
        "What does ops.compose(x) do? Show me its tests.",
        "How does this work in src/flow.ts with ops.compose(x)?",
        "How does the Runner constructor use ops.compose(x)?",
        "What happens when I call ops.compose(x) from the build() method?",
        "How does ops.build handle an exception from ops.compose(x)?",
        "How does self.build handle an exception from ops.compose(x)?",
        "How does this.build handle an exception from ops.compose(x)?",
        "How does this->build handle an exception from ops.compose(x)?",
        "How does self.compose compare with ops.compose(x)?",
        "How does `build` handle an exception from ops.compose(x)?",
        "How does get_runner().build() handle an exception from ops.compose(x)?",
        "How does (*Builder).build(x) handle an exception from ops.compose(x)?",
        "What does ops.compose(clean(x), save) do?",
        "How do I test ops.compose(x)?",
        "How is ops.compose(x) tested?",
        "Which tests cover ops.compose(x)?",
        "Which specs cover ops.compose(x)?",
        "Which unit specs exercise ops.compose(x)?",
        "What does the build function do before ops.compose(x)?",
        "How does the build method handle exceptions from ops.compose(x)?",
        "What does the function build do after ops.compose(x)?",
        "What does this code do?\n~~~py\ncompose(x)\n~~~",
        "What does this code do?\n```py\ncompose(x)\n```",
        "What does the documentation say about ops.compose(x)?",
        "Which functions wrap ops.compose(x)?",
        "Which functions return ops.compose(x)?",
        "What returns ops.compose(x)?",
        "What class methods delegate to ops.compose(x)?",
        "Which components pass their output through ops.compose(x)?",
        "What other routines depend on ops.compose(x)?",
        (
            "A data ingestion job pulls records from several services and normalizes each "
            "item before writing it to disk. When the input is valid the result looks fine. "
            "When an empty stream arrives the output changes depending on whether optional "
            "arguments were supplied. We need examples of both behaviors for the new release. "
            "Which tests should cover ops.compose(x)?"
        ),
        "Where does ops.compose(x) run?",
        "What is the location of ops.compose(x)?",
        "Which module contains ops.compose(x)?",
        "Which directory contains ops.compose(x)?",
        "Which package contains ops.compose(x)?",
        "What namespace contains ops.compose(x)?",
        "Which class owns ops.compose(x)?",
    ],
)
def test_another_target_keeps_ordinary_body_order(query: str) -> None:
    assert called_body(query, [_body("ops::build"), _body("ops::compose")]) is None


@pytest.mark.parametrize("other", ["Queue.x", "`x`", "this->x", "owner::x"])
def test_short_names_still_identify_a_second_result(other: str) -> None:
    rows = [_body("ops::Queue::x"), _body("ops::compose")]
    assert called_body(f"How does {other} handle exceptions from ops.compose(x)?", rows) is None


def test_a_matching_method_suffix_cannot_change_the_written_owner() -> None:
    rows = [_body("foo.bar::Runner", kind="class_skeleton"), _body("baz.bar::Runner::compile")]
    assert called_body("What does foo.bar.Runner.compile(x) do?", rows) is None


@pytest.mark.parametrize("prefix", ["alpha.", "this.", "self.", "Queue::", "obj->"])
def test_a_partial_module_suffix_cannot_displace_another_result(prefix: str) -> None:
    rows = [_body("alpha.ops::build"), _body("beta.ops::compose", path="beta/ops.ts")]
    assert called_body(f"What does {prefix}ops.compose(x) return?", rows) is None
    assert called_body("What does beta.ops.compose(x) return?", rows) == 1
    assert called_body("What does compose(x) return?", rows) == 1


@pytest.mark.parametrize("prefix", ["this->", "cfg -> ", "cfg . ", "cfg :: ", "get()->", "cfg?."])
def test_a_member_expression_cannot_restart_at_a_matching_suffix(prefix: str) -> None:
    rows = [_body("Runner", kind="class_skeleton"), _body("ops::compose", path="src/ops.cpp")]
    assert called_body(f"What does {prefix}ops.compose(x) return?", rows) is None
    assert called_body("What does ops::compose(x) return?", rows) == 1


@pytest.mark.parametrize("path", ["spec/ops_spec.rb", "src/OpsTests.cs"])
def test_an_explicit_request_for_tests_keeps_their_source(path: str) -> None:
    rows = [_body("suite::setup", path=path), _body("ops::compose")]
    assert called_body("Which tests cover ops.compose(x)?", rows) is None
    assert called_body("How is ops.compose(x) tested?", rows) is None
    assert called_body("How do we exercise ops.compose(x)?", rows) is None
    rows[1].path = path
    assert called_body("How does ops.compose(x) work?", rows) is None


async def test_a_member_keeps_the_body_that_can_reach_the_joined_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    query = "What does ops.compose(clean, save) pass to the last function?"
    full, _, _ = await _find(query, token_budget=0)
    card = budget_units(full, 0, bodies="none")[0][0]
    cap = sum(
        estimate_unit_tokens(u.model_copy(update={"namespace": ns}))
        for u, ns in ((full[0], "code-a"), (card, "code-b"))
    )
    assert cap < sum(map(estimate_unit_tokens, full))
    inp = CodeSearchInput(
        query=query, top_k=2, bodies="auto", token_budget=cap, namespaces=["code-a", "code-b"]
    )
    keys = {}

    def memo_key(request: CodeSearchInput) -> str:
        return search_memo.key_for(
            request,
            embedding_model="steps",
            rerank="none",
            token_budget=cap,
            recent_dirs=[],
            thresholds=(0.0, 0.0, 0.0),
        )

    async def single(request: CodeSearchInput) -> CodeSearchOutput:
        keys[request.namespace] = memo_key(request)
        page, _, _ = await _find(query, token_budget=cap)
        return CodeSearchOutput.model_construct(results=page, abstain=False)

    answered, dropped = await search_fanout.run_all(inp, inp.namespaces, single, timeout_ms=3000)
    assert not dropped
    joined = search_fanout.interleave(answered, inp.namespaces, inp.top_k)
    page, cost = search_fanout.budget(joined, inp)
    assert [u.unit_id for u in page] == ["first", "first"]
    assert [bool(u.body) for u in page] == [True, False]
    assert cost == cap
    for ns in inp.namespaces:
        assert keys[ns] != memo_key(inp.model_copy(update={"namespace": ns, "namespaces": []}))


@pytest.mark.parametrize(
    "case", ["overload", "test", "skeleton", "elided", "namespace", "method", "tail"]
)
def test_an_uncertain_target_cannot_displace_another_body(case: str) -> None:
    rows = [_body("ops::build"), _body("ops::compose")]
    if case == "overload":
        rows.append(_body("ops::compose#2"))
    if case == "test":
        rows[1].path = "tests/flow.test.ts"
    if case == "skeleton":
        rows[1].kind = "class_skeleton"
    if case == "elided":
        rows[1].elided = True
    if case == "tail":
        rows[1].body = "# … continued from def compose(first, last):\n    return last\n"
    if case == "namespace":
        rows[0].namespace = "elsewhere"
    if case == "method":
        rows[1].symbol = "more::Other::compose"
    assert called_body("What does ops.compose(x) do?", rows) is None


def test_a_preferred_body_that_cannot_fit_keeps_the_original_page() -> None:
    rows = [_body("Task", kind="class_skeleton"), _body("task::check"), _body("task::run")]
    rows[1].body *= 100
    cards, _ = budget_units(rows, 0, bodies="none")
    for budget in (0, estimate_unit_tokens(cards[0]), 1_000):
        for mode in ("auto", "none"):
            assert budget_units(rows, budget, bodies=mode, preferred_body=1) == budget_units(
                rows, budget, bodies=mode
            )


@pytest.mark.parametrize("overrides", [{"sort_by": "fan_in"}, {"path_prefix": "src/"}])
async def test_an_explicit_order_or_scope_keeps_body_order(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str]
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    query = "What does ops.compose(clean, save) pass to the last function?"
    page, _, _ = await _find(query, token_budget=0, **overrides)
    cards, _ = budget_units(page, 0, bodies="none")
    budget = estimate_unit_tokens(page[0]) + estimate_unit_tokens(cards[1])
    after, _, _ = await _find(query, token_budget=budget, **overrides)
    assert after == budget_units(page, budget)[0]


@pytest.mark.parametrize("owner", ["Runner", "Workflow", "Suite", "Guide"])
def test_the_method_owner_does_not_turn_a_behavior_question_into_a_test_request(owner: str) -> None:
    rows = [_body(f"ops::{owner}", kind="class_skeleton"), _body(f"ops::{owner}::compile")]
    assert called_body(f"What does {owner}.compile(x) return?", rows) == 1
    assert called_body(f"How do I test {owner}.compile(x)?", rows) is None


def test_a_cpp_class_does_not_need_an_enclosing_namespace() -> None:
    rows = [
        _body("Engine", kind="class_skeleton", path="src/engine.h"),
        _body("Other::compile", path="src/compiler.cpp"),
    ]
    assert called_body("What does Engine::compile(x) return?", rows) is None
    assert called_body("What does Other::compile(x) return?", rows) == 1


@pytest.mark.parametrize(
    "receiver",
    ["Queue", "queue", "pkg.Queue", "Queue::Inner", "self", "this", "cls", "super", "worker"],
)
def test_a_free_function_cannot_displace_the_named_receiver(receiver: str) -> None:
    rows = [_body("src.queue::Queue", kind="class_skeleton"), _body("src.ops::compose")]
    rows[0].body = "class Queue {\n  static compose(x);\n}\n"
    assert called_body(f"What does {receiver}.compose(x) return?", rows) is None
    assert called_body(f"What does {receiver}->compose(x) return?", rows) is None


def test_a_long_argument_list_cannot_hide_a_second_named_target() -> None:
    rows = [_body("src.ops::build"), _body("src.ops::compose")]
    query = "What does ops.compose(raw_url, raw_body, http_headers, path_params, query_params, user_name, config_path) pass to `build`?"
    assert called_body(query, rows) is None


@pytest.mark.parametrize(
    ("path", "symbol"),
    [
        ("src/ops/__init__.py", "src.ops.__init__::compose"),
        ("ops.py", "/ops.py::compose"),
        ("src/ops/__init__.py", "src.ops.__init__::compose#2"),
    ],
)
def test_another_python_import_can_match_the_same_call(path: str, symbol: str) -> None:
    rows = [_body(symbol, path=path), _body("src.alt.ops::compose", path="src/alt/ops.py")]
    assert called_body("What does ops.compose(clean, save) return?", rows) is None
    assert called_body("What does alt.ops.compose(clean, save) return?", rows) == 1


@pytest.mark.parametrize("request_text", ["Which tests cover", "What documentation covers"])
def test_a_truncated_setup_cannot_hide_the_actual_request(request_text: str) -> None:
    setup = " ".join(f"value{i}" for i in range(530))
    rows = [_body("src.flow::build"), _body("src.ops::compose", path="src/ops.py")]
    assert called_body(f"{setup}. {request_text} ops.compose(x)?", rows) is None


def test_another_result_can_identify_the_written_owner() -> None:
    assert (
        called_body(
            "What does unrelated.library.ops.compose(x) return?",
            [_body("src.flow::build"), _body("src.ops::compose", path="src/ops.py")],
        )
        is None
    )
    rows = [
        _body("src.alpha.ops::build", path="src/alpha/ops.py"),
        _body("src.ops::compose", path="src/ops.py"),
    ]
    assert called_body("What does alpha.ops.compose(x) return?", rows) is None
    assert called_body("What does src.alpha.ops.compose(x) return?", rows) is None
    rows[0].symbol = "src.lib.alpha.ops::build"
    assert called_body("What does alpha.ops.compose(x) return?", rows) is None
    rows[0] = _body("app::Client", kind="class_skeleton")
    assert called_body("How does Client.send handle exceptions from ops.compose(x)?", rows) is None


def test_a_package_can_reexport_a_function_from_a_private_module() -> None:
    rows = [_body("src.util::build"), _body("src.util._impl::compose", path="src/util/_impl.py")]
    assert called_body("What does util.ops.compose(x) return?", rows) == 1
    assert called_body("What does unrelated.ops.compose(x) return?", rows) is None
    assert called_body("What does self.compose(x) return?", rows) is None
    assert called_body("What does self.ops.compose(x) return?", rows) is None
    assert called_body("What does queue.compose(x) return?", rows) is None
    assert called_body("What does util.Queue.compose(x) return?", rows) is None
    assert called_body("What does obj->compose(x) return?", rows) is None


@pytest.mark.parametrize("reference", ["parse.parse", "lib.parse.parse", "parse::parse"])
def test_the_module_and_function_can_share_a_name(reference: str) -> None:
    rows = [_body("ops::build"), _body("lib.parse::parse")]
    assert called_body(f"How does {reference}(x) handle empty input?", rows) == 1
    assert called_body(f"How does {reference}(x) compare with other.parse(y)?", rows) is None


@pytest.mark.parametrize(
    "query",
    [
        "What should I assert in my test for Runner.compile(x)?",
        "What does the assertion in my test of Runner.compile(x) prove?",
        "What should I include in my test for Runner.compile(x)?",
        "What should I assert for Runner.compile(x)?",
        "In my test Runner.compile(x) throws. Which assertions cover this?",
        "In my test Runner.compile(x) throws. How do I test the other branch?",
    ],
)
def test_a_request_about_a_test_cannot_trade_its_outline_for_the_call(query: str) -> None:
    rows = [
        _body("test_flow::RunnerTests", kind="class_skeleton", path="tests/test_flow.py"),
        _body("ops::Runner::compile"),
    ]
    assert called_body(query, rows) is None


async def test_whitespace_in_prose_keeps_body_selection_consistent_with_the_memo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", False)
    query = "What will ops.compose(clean, save) return?"
    full, _, _ = await _find(query, token_budget=0)
    cards = budget_units(full, 0, bodies="none")[0]
    cap = estimate_unit_tokens(full[0]) + estimate_unit_tokens(cards[1])
    for q in (query, "     " + query, query.replace(" ", "   "), query.replace(" ", "\n")):
        page, _, _ = await _find(q, token_budget=cap)
        assert [u.body for u in page] == ["", full[1].body]


def test_a_pair_only_takes_priority_when_both_bodies_fit() -> None:
    rows = [_body(f"ops::{name}") for name in ("build", "reader", "writer", "other")]
    cards, _ = budget_units(rows, 0, bodies="none")
    expected = [cards[0], rows[1], rows[2], cards[3]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert budget_units(rows, cap)[0] != expected
    assert budget_units(rows, cap, body_group=(1, 2)) == (expected, cap)
    for budget in (0, 1, cap // 2, cap - 1, cap + 1000):
        assert budget_units(rows, budget, body_group=(1, 2)) == budget_units(rows, budget)
    assert budget_units(rows[:2], cap, body_group=(1, 2)) == budget_units(rows[:2], cap)
    assert budget_units(rows, cap, bodies="none", body_group=(1, 2))[0] == cards

"""A question about calls on one Go value can need more than the first declaration."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_related_methods import _order, _state


def _unit(symbol: str, body: str, line: int, path: str = "bundle.go") -> CodeUnit:
    return CodeUnit(
        path=path,
        symbol=f"/.pack::{symbol}",
        unit_id=symbol,
        kind="class_skeleton" if body.startswith("type ") else "function",
        start_line=line,
        end_line=line + len(body.splitlines()) - 1,
        body=body,
        via="both",
        score=1 / line,
        lexical_rank=line,
    )


def _pin(st: _SearchState, *rows: CodeUnit) -> None:
    st.definition_rows = [
        {"chunk_id": u.unit_id, "symbol_ids": [u.symbol], "kind": "function"} for u in rows
    ]
    st.work["named_definitions"] = len(rows)


def _fill() -> list[CodeUnit]:
    return [_unit(f"item{n}", f"func item{n}() {{}}", n) for n in range(30, 35)]


_PAIR = (
    "I am generating documentation. I build a slice and call bundle.Handlers(items...). "
    "What does it contain afterward? If I then call bundle.Handlers(other...), "
    "which handlers does bundle.GetHandlers() list?"
)
_GET = _unit("Bundle::GetHandlers", "func (b *Bundle) GetHandlers() []int { return b.ids }", 1)
_SET = _unit("Bundle::Handlers", "func (b *Bundle) Handlers(ids ...int) { b.ids = ids }", 40)


async def test_two_calls_on_the_same_value_resolve_the_shared_receiver() -> None:
    other = _unit("Page::Handlers", "func (p *Page) Handlers(ids ...int) {}", 41)
    ranked = [_GET, *_fill(), other, _SET]
    st = _state()
    placed = await place_related(st, ranked, _PAIR, [])
    assert st.body_group == (_GET.unit_id, _SET.unit_id)
    assert [u.unit_id for u in placed[:2]] == list(st.body_group)
    assert [u.score for u in placed] == [u.score for u in ranked]
    # The other qualified name keeps its slot even though only one owner fits.
    assert [u.lexical_rank for u in placed] == [1, 40, 30, 31, 32, 33, 41, 34]


@pytest.mark.parametrize("hidden", [False, True])
@pytest.mark.parametrize("receiver", ["Bundle", "bundle", "BUNDLE"])
async def test_a_receiver_can_belong_to_another_package(hidden: bool, receiver: str) -> None:
    others = [
        u.model_copy(
            update={
                "symbol": u.symbol.replace("/.pack::Bundle", f"other.alt::{receiver}"),
                "body": u.body.replace("*Bundle", f"*{receiver}"),
                "path": "other/bundle.go",
                "unit_id": "alt." + u.unit_id,
            }
        )
        for u in (_GET, _SET)
    ]
    rows = [_GET, *([] if hidden else others), *_fill(), _SET]
    query = (
        "In the alt package, what does bundle.GetHandlers() return after bundle.Handlers(items...)?"
    )
    state = _state()
    assert await place_related(state, rows, query, others if hidden else []) is rows
    assert not state.body_group and not state.group_question
    if hidden:
        return
    order = await _order(state, rows, query)
    assert not state.body_group
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*order[:3], *cards[3:]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        state,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert others[1].unit_id in [u.unit_id for u in state.result.units if not u.elided]
    assert state.result.tokens_returned <= cap


@pytest.mark.parametrize(
    "query", [_PAIR, _PAIR.replace(" call", "  call"), _PAIR.replace("then ", "then\n")]
)
async def test_the_verified_receiver_survives_the_body_budget(query: str) -> None:
    body = "func (p *Page) Handlers(ids ...int) {\n" + "    log(ids)\n" * 48 + "}"
    rival = _unit("Page::Handlers", body, 2, "page.go")
    source = _SET.model_copy(update={"body": body.replace("p *Page", "b *Bundle"), "end_line": 89})
    rows = [_GET, rival, *_fill(), source]
    st = _state()
    order = await _order(st, rows, query)
    assert order[:2] == rows[:2]
    assert order[2].unit_id == source.unit_id
    cards, _ = budget_units(order[:3], 0, bodies="none")
    cap = max(
        sum(map(estimate_unit_tokens, [order[0], cards[1], order[2]])),
        sum(map(estimate_unit_tokens, [order[0], order[1], cards[2]])),
    )
    regular, _ = budget_units(order[:3], cap)
    assert regular[1].body == rival.body and regular[2].elided
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=3,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=query,
    )
    assert st.result.units[2].body == source.body
    assert st.result.tokens_returned <= cap


_VISIT = "With Bundle.Visit, what order do I get when the callback returns pack.Skip?"
_TYPE = _unit(
    "Bundle",
    "type Bundle struct {\n" + "".join(f"    value{n} int\n" for n in range(80)) + "}",
    100,
)
_WRAP = _unit(
    "Bundle::Visit",
    "func (b *Bundle) Visit(fn Visitor) error {\n    return b.visit(fn, []int{})\n}",
    6,
)
_INNER = _unit(
    "Bundle::visit",
    "func (b *Bundle) visit(fn Visitor, path []int) error {\n"
    "    if err := fn(path); err != Skip { return err }\n    return nil\n}",
    50,
)


@pytest.mark.parametrize("cross_file", [False, True])
@pytest.mark.parametrize("saturation", [0.0, 0.5])
async def test_an_existing_direct_call_keeps_all_its_helpers_and_its_short_page(
    monkeypatch: pytest.MonkeyPatch,
    cross_file: bool,
    saturation: float,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", saturation)
    method = _unit(
        "Bundle::Visit",
        "func (b *Bundle) Visit(fn Visitor) error { b.check(); return b.visit(fn, nil) }",
        3,
    )
    guard = _unit("Bundle::check", "func (b *Bundle) check() {}", 60)
    a, *rest = _fill()
    rows = [
        u.model_copy(update={"score": 1 / i})
        for i, u in enumerate([_TYPE, a, method, *rest, _INNER, guard], 1)
    ]
    if cross_file:
        rows[-2].path = "visit.go"
    query = "What does bundle.Visit(fn) return?"
    for k in (2, 5):
        st = _state()
        order = await _order(st, rows, query, k=k)
        assert [u.unit_id for u in order[:4]] == [u.unit_id for u in (_TYPE, method, guard, _INNER)]
        direct = (method.unit_id, guard.unit_id)
        assert st.body_group == (direct if cross_file else (*direct, _INNER.unit_id))
        assert st.supporting_ids == ((_INNER.unit_id,) if cross_file else ())


@pytest.mark.parametrize("saturation", [0.0, 0.5])
async def test_a_package_function_can_have_the_same_spelling_as_an_instance_call(
    monkeypatch: pytest.MonkeyPatch, saturation: float
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", saturation)
    package = _unit(
        "Visit", "func Visit(fn Visitor) error { return visit(fn) }", 15, "bundle/use.go"
    )
    package.symbol = "bundle.bundle::Visit"
    helper = _unit("visit", "func visit(fn Visitor) error { return fn(nil) }", 21, "bundle/use.go")
    helper.symbol = "bundle.bundle::visit"
    query = "In the bundle package, what does bundle.Visit(fn) return?"
    rows = [_TYPE, package, _WRAP, helper, *_fill(), _INNER]
    st = _state()
    _pin(st, package)
    order = await _order(st, rows, query, k=4)
    assert helper.unit_id in [u.unit_id for u in order[:4]]
    assert _INNER.unit_id not in st.body_group
    hidden = [_TYPE, _fill()[0], _WRAP, helper, _INNER]
    assert await place_related(_state(), hidden, query, [package]) is hidden


@pytest.mark.parametrize("start", ["what order", "which order"])
async def test_a_request_for_traversal_order_needs_no_return_verb(start: str) -> None:
    rows = [_TYPE, _WRAP, *_fill(), _INNER]
    st = _state()
    order = await place_related(st, rows, f"With Bundle.Visit, {start} do I get?", [])
    assert order[2].unit_id == _INNER.unit_id
    assert st.body_group == (_WRAP.unit_id, _INNER.unit_id)


async def test_a_named_method_keeps_its_slot_and_gets_its_private_implementation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    a, *tail = _fill()
    ranked = [_TYPE, a, _WRAP, *tail, _INNER]
    st = _state()
    _pin(st, _WRAP)
    order = await _order(st, ranked, _VISIT)
    assert [u.unit_id for u in order[:4]] == ["Bundle", "item30", "Bundle::Visit", "Bundle::visit"]
    for k in (1, 3, len(ranked)):
        retry = _state()
        _pin(retry, _WRAP)
        assert await _order(retry, ranked, _VISIT, k=k) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*cards[:2], *order[2:4], cards[4]]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_VISIT,
    )
    assert st.result.units[2:4] == order[2:4]
    assert st.result.tokens_returned <= cap


_BUILD = (
    'I set Options("text").Strict(true). After bundle.Build("file"), '
    "what are the fields on the result?"
)
_OPTIONS = _unit("Bundle::Options", "func (b *Bundle) Options(s string) *Bundle { return b }", 1)
_ALSO = _unit("Page::Options", "func (p *Page) Options(s string) {}", 2)
_PUBLIC = _unit(
    "Bundle::Build", "func (b *Bundle) Build(s string) string { return b.mode.out.render(s) }", 12
)
_PRIVATE = _unit(
    "printer::render", "func (p *printer) render(s string) string { return s }", 50, "output.go"
)
_SHAPES = [
    _unit("Bundle", "type Bundle struct {\n    config\n}", 60),
    _unit("config", "type config struct {\n    mode format\n}", 65),
    _unit("format", "type format struct {\n    out *printer\n}", 70, "output.go"),
]


async def test_an_embedded_field_can_name_the_type_that_implements_the_call() -> None:
    a, b, *tail = _fill()
    rows = [_OPTIONS, _ALSO, a, b, _PUBLIC, *tail, _PRIVATE, *_SHAPES]
    st = _state()
    _pin(st, _OPTIONS, _ALSO)
    order = await place_related(st, rows, _BUILD, [])
    assert order[:2] == rows[:2]
    assert [u.unit_id for u in order[2:4]] == [_PUBLIC.unit_id, _PRIVATE.unit_id]
    assert st.body_group == (_PUBLIC.unit_id, _PRIVATE.unit_id)


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("same", [False, True])
@pytest.mark.parametrize(
    "selector", ["b.normal.build", "b.normal.\n        build", "b.normal. /* output */ build"]
)
async def test_different_field_targets_keep_the_ranked_body_under_budget(
    unknown: bool, same: bool, selector: str
) -> None:
    outer = _unit(
        "Bundle::Build",
        "func (b *Bundle) Build(s string) string {\n"
        '    if s == "" { return b.fallback.build(s) }\n'
        f"    return {selector}(s)\n}}",
        12,
    )
    normal = _unit(
        "printer::build", "func (p *printer) build(s string) string { return s }", 50, "output.go"
    )
    fallback = _unit(
        "fallbackPrinter::build",
        'func (p *fallbackPrinter) build(s string) string { return "default" }',
        53,
        "fallback.go",
    )
    field = "other" if unknown else "normal"
    fallback_type = "printer" if same else "fallbackPrinter"
    shape = _unit(
        "Bundle",
        f"type Bundle struct {{\n    fallback *{fallback_type}\n    {field} *printer\n}}",
        60,
    )
    rows = [_OPTIONS, _ALSO, outer, normal, *_fill(), fallback, shape]
    st = _state()
    _pin(st, _OPTIONS, _ALSO)
    order = await _order(st, rows, _BUILD)
    if same and not unknown:
        assert st.body_group == (outer.unit_id, normal.unit_id)
    else:
        assert not st.body_group
    assert normal.unit_id in [u.unit_id for u in order[:5]]
    cap = budget_units(order[:5], 0)[1]
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        order,
        top_k=5,
        bodies="auto",
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_BUILD,
    )
    assert normal.body in [u.body for u in st.result.units]
    assert st.result.tokens_returned <= cap


async def test_a_public_method_can_do_work_around_a_private_method_with_the_same_spelling() -> None:
    outer = _unit(
        "Bundle::Build",
        "func (b *Bundle) Build(s string) string {\n"
        "    if len(s) == 0 { return s }\n"
        '    return "id=" + b.mode.out.build(s)\n}',
        12,
    )
    inner = _unit(
        "printer::build", "func (p *printer) build(s string) string { return s }", 50, "output.go"
    )
    rows = [_OPTIONS, _ALSO, outer, *_fill(), _PRIVATE, inner, *_SHAPES]
    st = _state()
    _pin(st, _OPTIONS, _ALSO)
    order = await place_related(st, rows, _BUILD, [])
    assert [u.unit_id for u in order[:4]] == [u.unit_id for u in (*rows[:3], inner)]


@pytest.mark.parametrize(
    "query",
    [
        "Which method calls bundle.Handlers() before bundle.GetHandlers()? What does it return?",
        "What does bundle.GetHandlers() return after page.Handlers()?",
        "What does bundle.GetHandlers() return after bundle.Handlers() and Reset()?",
        "What does bundle.GetHandlers() return after bundle.Handlers() and pack.Reset()?",
        "What does bundle.GetHandlers() return after bundle.Handlers() and bundle.Clear()?",
        "What does bundle.GetHandlers() return after bundle.Handlers()? Give examples?",
        "What does bundle.GetHandlers() return after bundle.Handlers()? Where is it defined?",
        'What does bundle.GetHandlers() return if the label is "bundle.Handlers()"?',
        "What does the documentation say about bundle.Handlers() and bundle.GetHandlers()?",
        "What does bundle.GetHandlers() return after bundle.Handlers()? What wraps it?",
        "What does bundle.GetHandlers() return after bundle.Handlers()? Who uses it?",
    ],
)
async def test_other_requests_do_not_change_the_order(query: str) -> None:
    rows = [_GET, *_fill(), _SET]
    assert await place_related(_state(), rows, query, []) is rows


@pytest.mark.parametrize(
    "body",
    [
        'return "b.mode.out.render(s)"',
        "return other.mode.out.render(s)",
        "return x.b.mode.out.render(s)",
        "return x. b.mode.out.render(s)",
        "b := new(Page); return b.mode.out.render(s)",
        "b, err := read(); return b.mode.out.render(s)",
        "if active { var b Page; return b.mode.out.render(s) }; return s",
        "return b.mode.out.render",
        "return b.mode.out.render(s",
        "return s // b.mode.out.render(s)",
    ],
)
async def test_a_private_method_name_requires_a_call_on_the_same_receiver(body: str) -> None:
    root = _PUBLIC.model_copy(
        update={"body": f"func (b *Bundle) Build(s string) string {{ {body} }}"}
    )
    rows = [_OPTIONS, _ALSO, root, *_fill(), _PRIVATE, *_SHAPES]
    assert await place_related(_state(), rows, _BUILD, []) is rows


@pytest.mark.parametrize(
    "change",
    [
        "test",
        "other_dir",
        "other_package",
        "type",
        "elided",
        "numbered",
        "overlap",
        "missing_shape",
        "hidden_shape",
        "hidden_private",
        "partial",
        "pinned",
        "ambiguous",
        "namespace",
        "shadow",
        "import",
        "two_bases",
    ],
)
async def test_only_unambiguous_declarations_in_one_go_package_count(change: str) -> None:
    st = _state()
    _pin(st, _OPTIONS, _ALSO)
    private = _PRIVATE.model_copy()
    shapes = [u.model_copy() for u in _SHAPES]
    hidden = []
    if change == "test":
        private.path = "output_test.go"
    elif change == "other_dir":
        private.path = "other/output.go"
    elif change == "other_package":
        private.symbol = "/.other::printer::render"
    elif change == "type":
        private.body = private.body.replace("*printer", "*writer")
    elif change == "elided":
        private.elided = True
    elif change == "numbered":
        private.symbol += "#2"
    elif change == "overlap":
        private.path = _PUBLIC.path
        private.start_line = private.end_line = _PUBLIC.start_line
    elif change == "missing_shape":
        shapes.pop()
    elif change == "hidden_shape":
        hidden.append(shapes[-1].model_copy(update={"unit_id": "base"}))
    elif change == "hidden_private":
        hidden.append(private.model_copy(update={"unit_id": "copy"}))
    elif change == "partial":
        st.result.legs_timed_out = ["lexical"]
    elif change == "pinned":
        _pin(st, private)
    elif change == "ambiguous":
        st.definition_rows[0]["symbol_ids"] = ["one", "two"]
    elif change == "namespace":
        private.namespace = "other"
    elif change == "shadow":
        shapes[0].body = shapes[0].body.replace("config", "config; mode writer")
    elif change == "import":
        shapes[-1].body = shapes[-1].body.replace("*printer", "*external.printer")
    elif change == "two_bases":
        shapes[0].body = shapes[0].body.replace("config", "config\n    extras")
        shapes[0].end_line += 1
    rows = [_OPTIONS, _ALSO, _PUBLIC, *_fill(), private, *shapes]
    assert await place_related(st, rows, _BUILD, hidden) is rows
    assert not st.body_group

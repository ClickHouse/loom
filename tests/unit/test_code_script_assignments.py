"""A factory can install several requested methods on one API object."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.script_assignments import select_methods
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.deadline import Budget
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_related_methods import _order
from tests.unit.test_code_script_factories import _state, _unit

_QUERY = "What do widget.initial() and widget.current() return after widget.cache.reset()?"
_PAIR = "What does widget.initial() return after widget.cache.reset()?"
_INSTALL = """export const install = (seed: number) => (target: Widget) => {
  target.initial = () => seed;
  (target as Widget).cache = {
    reset: () => {
      seed = 0;
    },
  };
  return seed;
};"""
_GETTER = "  const current: () => number = () => count;\n"
_FACTORY = (
    "const make = () => {\n"
    "  let count = 0;\n"
    "  const initial = () => count;\n" + _GETTER + "  const api = { initial, current };\n"
    "  return api;\n};\n"
)


def _rows() -> list[CodeUnit]:
    root = _unit("Options", "interface Options {\n" + "    // configuration\n" * 30 + "}\n")
    root.kind = "class_skeleton"
    factory = _unit("make", _FACTORY, start=60, path="lib/data.ts")
    factory.symbol = "lib.data::make"
    helper = _unit("install", _INSTALL, start=80)
    others = [
        _unit(f"item{i}", "function item() {\n" + "  // detail\n" * 80 + "}", path=f"lib/{i}.ts")
        for i in range(3)
    ]
    rows = [root, factory, *others[:2], helper, others[-1]]
    for i, row in enumerate(rows, 1):
        row.score = 1 / i
        row.vector_rank = i
    return rows


async def _serve(
    st: _SearchState, page: list[CodeUnit], cap: int, *, bodies: str = "auto", count: int = 5
) -> list[CodeUnit]:
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        page,
        top_k=count,
        bodies=bodies,
        token_budget=cap,
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert st.result.tokens_returned == sum(map(estimate_unit_tokens, st.result.units))
    assert not cap or st.result.tokens_returned <= cap
    return st.result.units


async def test_a_tight_page_can_show_both_the_installer_and_one_physical_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows = _rows()
    state = _state()
    before = [u.model_copy() for u in rows]
    order = await _order(state, rows, _QUERY)
    assert not state.body_group
    assert order == before == state.result.pool
    choice = await select_methods(state, order, _QUERY, [])
    assert choice and choice[0] == 4
    getter = choice[1]
    assert getter and getter.body == _GETTER
    assert getter.granularity == "window" and getter.start_line == getter.end_line == 63
    cards, _ = budget_units(rows[:5], 0, bodies="none")
    expected = [cards[0], getter, cards[2], cards[3], rows[4]]
    cap = sum(map(estimate_unit_tokens, expected))
    assert await _serve(state, order, cap) == expected
    assert await _serve(state, order, cap, bodies="none") == cards
    assert await _serve(state, order, 0) == rows[:5]
    assert await _serve(state, order, cap, count=2) == budget_units(rows[:2], cap)[0]
    assert order == before == state.result.pool
    assert await _order(_state(), rows, _QUERY, k=2) == order
    assert await _order(_state(), rows, _QUERY, k=6) == order


async def test_a_getter_that_cannot_fit_keeps_the_original_page() -> None:
    rows, state = _rows(), _state()
    rows[0].body = "interface Options {\n" + "  // option\n" * 7 + "}\n"
    rows[0].end_line = len(rows[0].body.splitlines())
    rows[1].body = rows[1].body.replace(
        _GETTER, "  const current = () => count + " + " + ".join(["offset"] * 18) + ";\n"
    )
    state.script_parts = []
    cards, _ = budget_units(rows[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*cards[:4], rows[4]]))
    original, _ = budget_units(rows[:5], cap)
    assert original[4].elided
    assert await _serve(state, rows, cap) == original


async def test_expired_or_unavailable_parser_cannot_move_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = Mock(side_effect=bounded_parse.ParseTimeout("busy"))
    monkeypatch.setattr(bounded_parse, "parse", parser)
    rows, state = _rows(), _state()
    state.result.budget = Budget(0)
    assert not await select_methods(state, rows, _QUERY, [])
    assert state.result.partial
    parser.assert_not_called()
    assert not await select_methods(_state(), rows, _QUERY, [])
    parser.assert_called_once()


async def test_later_pages_do_not_spend_the_first_pages_parse_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, state = _rows(), _state()
    parser = Mock(side_effect=AssertionError("unexpected parse"))
    monkeypatch.setattr(bounded_parse, "parse", parser)
    state.script_parts = []
    state.result.budget = Budget(0)
    cards, cap = budget_units(rows[:2], 0, bodies="none")
    assert await _serve(state, rows, cap, count=2) == cards
    parser.assert_not_called()
    assert not state.result.partial
    assert not state.result.budget.cut


async def test_a_compact_class_method_does_not_supply_a_module_getter() -> None:
    rows, state = _rows(), _state()
    rows[1].symbol = "lib.data::Widget::make"
    rows[
        1
    ].body = "make() { const current = () => 1; const api = { initial, current }; return api; }"
    rows[1].end_line = rows[1].start_line
    state.script_parts = []
    _, cap = budget_units(rows[:5], 0, bodies="none")
    original, _ = budget_units(rows[:5], cap)
    assert original[4].elided
    assert await _serve(state, rows, cap) == original


async def test_a_timeout_cannot_make_one_factory_look_unique(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _rows()
    rows[2] = _unit("extra", _FACTORY.replace("make", "extra"), path="lib/other.ts")
    parse = bounded_parse.parse

    def busy(parser: Any, source: bytes) -> Any:
        if b"const extra" in source:
            raise bounded_parse.ParseTimeout("busy")
        return parse(parser, source)

    parser = Mock(side_effect=busy)
    monkeypatch.setattr(bounded_parse, "parse", parser)
    assert not await select_methods(_state(), rows, _QUERY, [])
    # Decide ambiguity before parsing either getter.
    parser.assert_called_once()


@pytest.mark.parametrize("path", ["src/menu.ts", "src/menu.js"])
async def test_direct_assignments_can_also_supply_both_calls(path: str) -> None:
    rows, st = _rows(), _state()
    rows[0].path = path
    rows[4] = _unit(
        "change",
        "function change(obj) {\n obj.start = () => 1;\n obj.stop = () => 2;\n}",
        path=path,
    )
    assert await select_methods(st, rows, "What do motor.start() and motor.stop() return?", []) == (
        4,
        None,
    )


async def test_a_single_continuation_can_complete_the_parse() -> None:
    rows, st = _rows(), _state()
    head, tail = _INSTALL.split("  return seed;")
    rows[4] = _unit("install", head, start=80)
    rest = _unit("install", "  return seed;" + tail, start=rows[4].end_line + 1)
    rest.unit_id = "tail"
    rest.body = continuation_prefix("//") + _INSTALL.partition("\n")[0] + "\n" + rest.body
    assert await select_methods(st, rows, _PAIR, [rest]) == (4, None)
    rest.start_line += 1
    other = _state()
    assert not await select_methods(other, rows, _PAIR, [rest])
    assert not other.body_group


@pytest.mark.parametrize(
    "question",
    [
        _QUERY.replace("widget.initial", "panel.initial"),
        _QUERY.replace("widget.initial", "other. widget.initial"),
        _QUERY.replace("widget.current()", "widget.current(1)"),
        _QUERY.replace("cache.reset", "cache.refresh"),
        _QUERY.replace("widget.cache.reset()", "widget.initial()"),
        "Which files define widget.initial() and widget.cache.reset()?",
        "Who calls widget.initial() and widget.cache.reset()?",
    ],
)
async def test_mixed_and_unrelated_requests_do_not_change_priority(question: str) -> None:
    rows, st = _rows(), _state()
    assert not await select_methods(st, rows, question, [])
    assert not st.body_group


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("target.initial", "other.initial"),
        ("target.initial =", "// target.initial ="),
        ("target.initial", "target = other;\n  target.initial"),
        ("target.initial", "target.initial = other;\n  target.initial"),
        ("target.initial =", "target.initial ==="),
        ("reset: ()", "reset: alternate, reset: ()"),
        ("reset: ()", "...base, reset: ()"),
        ("reset: ()", "reset: value, other: ()"),
        ("target: Widget", "other: Widget"),
        ("export const", "export let"),
        ("install", "other"),
        ("return seed", "return (seed"),
    ],
)
async def test_an_unverified_method_keeps_the_original_page(before: str, after: str) -> None:
    rows, st = _rows(), _state()
    rows[4] = _unit("install", _INSTALL.replace(before, after), start=80)
    assert not await select_methods(st, rows, _PAIR, [])
    assert not st.body_group


@pytest.mark.parametrize(
    "case", ["unrelated", "destructured", "changed", "spread", "mutable", "parameter", "ambiguous"]
)
async def test_an_unproven_getter_does_not_displace_its_source(case: str) -> None:
    rows, st = _rows(), _state()
    source = _FACTORY
    if case == "unrelated":
        source = source.replace("initial, current", "extra, current")
    elif case == "destructured":
        source = source.replace("initial, current", "current: other")
    elif case == "changed":
        source = source.replace("return api;", "api.current = other;\n  return api;")
    elif case == "spread":
        source = source.replace("initial, current", "initial, current, ...other")
    elif case == "mutable":
        source = source.replace("const api", "var api")
    elif case == "parameter":
        source = source.replace("= () => count;", "= (x) => count;")
    else:
        rows[2] = _unit("extra", source.replace("make", "extra"), path="lib/other.ts")
    rows[1] = _unit("make", source, path="lib/data.ts")
    assert not await select_methods(st, rows, _QUERY, [])
    assert not st.body_group


@pytest.mark.parametrize(
    "reason", ["definition", "other", "partial", "called", "scope", "protected", "hidden", "late"]
)
async def test_uncertainty_leaves_the_page_alone(reason: str) -> None:
    rows, st = _rows(), _state(named=reason == "definition")
    hidden = []
    if reason == "other":
        rows[4].path = "lib/other.ts"
    elif reason == "partial":
        st.result.legs_timed_out = ["vector"]
    elif reason == "called":
        st.work["called_helpers_ms"] = 0
    elif reason == "scope":
        st.constrained = True
    elif reason == "protected":
        st.body_group = ("item1",)
    elif reason == "hidden":
        hidden.append(_unit("also", _INSTALL, path="lib/alt.ts"))
    elif reason == "late":
        rows[4], rows[5] = rows[5], rows[4]
    assert not await select_methods(st, rows, _QUERY, hidden)
    assert st.body_group == (("item1",) if reason == "protected" else ())

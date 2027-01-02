"""A resolved Go wrapper can forward a result through generic functions."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.domain.deadline import Budget
from server.code.domain.units import CodeUnit, estimate_unit_tokens
from tests.unit.test_code_go_method_path import _fill, _pin, _unit
from tests.unit.test_code_related_methods import _order, _state

_QUERY = "I call pack.Entries(src) twice. What does it return if the first element is invalid?"
_IDS = ("Entries", "entries", "collect", "readOne")


def _rows() -> list[CodeUnit]:
    return [
        _unit(
            "Entries",
            "func Entries(x any) ([]int, error) { return entries[int](x) }",
            1,
            "zz_generated.go",
        ),
        _unit("Collect", "func Collect(v any) string { return prefix(v) }", 4),
        *_fill(),
        _unit(
            "entries",
            "func entries[T Number](x any) ([]T, error) {\n"
            "    result, err := collect[T](x)\n"
            "    if err != nil { return nil, err }\n"
            "    return result, nil\n}",
            80,
            "helpers.go",
        ),
        _unit(
            "collect",
            "func collect[E Number](x any) ([]E, error) {\n"
            "    xs := items(x)\n"
            "    if v, ok := x.([]E); ok { return v, nil }\n"
            "    out := make([]E, len(xs))\n"
            "    for i, item := range xs {\n"
            "        v, err := readOne[E](item)\n"
            "        if err != nil { return nil, err }\n"
            "        out[i] = v\n"
            "    }\n"
            "    return out, nil\n}",
            98,
            "helpers.go",
        ),
        _unit(
            "readOne",
            "func readOne[Item Number](v any) (Item, error) { return decode(v) }",
            16,
            "decode.go",
        ),
    ]


@pytest.mark.parametrize("path", ["zz_generated.go", "api.go"])
async def test_the_concrete_type_reaches_only_the_matching_package_calls(path: str) -> None:
    st, rows = _state(), _rows()
    rows[0].path = path
    _pin(st, rows[0])
    order = await place_related(st, rows, _QUERY, [])
    assert tuple(u.unit_id for u in order[:4]) == _IDS
    assert order[4].unit_id == "Collect"
    assert st.body_group == _IDS
    assert [r.score for r in order] == [r.score for r in rows]
    assert {r.unit_id: r.lexical_rank for r in order} == {r.unit_id: r.lexical_rank for r in rows}


@pytest.mark.parametrize("k", [2, 5, 8])
async def test_page_size_does_not_change_the_pool(k: int) -> None:
    st, rows = _state(), _rows()
    _pin(st, rows[0])
    ranked = await _order(st, rows, _QUERY, k=k)
    assert [u.unit_id for u in ranked[:4]] == list(_IDS)
    assert st.result.pool == ranked
    cap = sum(map(estimate_unit_tokens, ranked[:k]))
    await _serve_page(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        top_k=k,
        bodies="auto",
        token_budget=cap,
        question=_QUERY,
        track_path="",
        embedder=None,
    )
    assert st.result.tokens_returned <= cap
    assert all(u.body for u in st.result.units[:4])
    assert [u.unit_id for u in st.result.units] == [u.unit_id for u in ranked[:k]]


@pytest.mark.parametrize(
    "arg", ["&src", "-1", '[]any{"x,y", 12}', "[]int{2, 3, 4}", "src,", "\n src,\n"]
)
async def test_a_single_argument_can_contain_commas(arg: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    order = await place_related(st, rows, _QUERY.replace("(src)", f"({arg})"), [])
    assert tuple(u.unit_id for u in order[:4]) == _IDS


@pytest.mark.parametrize("arg", ["src, &opts", "src, -1", "src, []int{1, 2}", "[]int{1, 2", ""])
async def test_the_wrapper_requires_one_argument(arg: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    assert await place_related(st, rows, _QUERY.replace("(src)", f"({arg})"), []) is rows


@pytest.mark.parametrize(("index", "value"), [(-3, "result"), (-2, "v")])
@pytest.mark.parametrize("step", ["if NAME, err = decode(x); err != nil", "if err != nil"])
async def test_a_guard_cannot_replace_the_tracked_value(index: int, value: str, step: str) -> None:
    rows, st = _rows(), _state()
    _pin(st, rows[0])
    replacement = step.replace("NAME", value)
    if step == "if err != nil":
        replacement = f"if failed {{ {value} = fallback }}; " + step
    rows[index].body = rows[index].body.replace("if err != nil", replacement)
    assert await place_related(st, rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "case",
    [
        "unresolved",
        "prefix",
        "other result",
        "ambiguous",
        "second name",
        "different scope",
        "hidden",
        "hidden wrapper",
        "expired",
        "another directory",
        "duplicate",
        "generated worker",
        "test entry",
        "vendor",
        "partial",
        "typed receiver",
        "multi binding",
        "typed binding",
        "more arguments",
        "loop receiver",
        "loop local",
        "loop declaration",
        "local receiver",
        "paths",
        "other package",
        "unrelated qualifier",
        "alias",
        "missing type",
        "wrong declaration",
        "type argument changed",
        "overloaded",
        "returned closure",
        "shadow",
        "not returned",
        "cycle",
        "only discarded",
        "nonlocal",
        "logging",
        "unsupported role",
    ],
)
async def test_ambiguous_or_unrelated_calls_preserve_existing_order(case: str) -> None:
    rows, st = _rows(), _state()
    root, helper, collect, leaf = rows[0], *rows[-3:]
    _pin(st, root)
    query = _QUERY
    hidden: list[CodeUnit] = []
    match case:
        case "unresolved":
            st.definition_rows = []
        case "prefix":
            st.result.path_prefix = "src"
        case "other result":
            st.imported_id = root.unit_id
        case "ambiguous":
            st.definition_rows[0]["ambiguous_scope"] = True
        case "second name":
            _pin(st, root, rows[1])
        case "different scope":
            helper.namespace = "other"
        case "hidden" | "hidden wrapper":
            source = helper if case == "hidden" else root
            hidden.append(source.model_copy(update={"unit_id": "second", "path": "other.go"}))
        case "expired":
            st.result.budget = Budget(0)
        case "another directory":
            helper.path = "other/helpers.go"
        case "duplicate":
            rows.append(helper.model_copy(update={"unit_id": "second", "path": "other.go"}))
        case "generated worker":
            helper.path = "zz_generated.go"
        case "test entry":
            root.path = "api_test.go"
        case "vendor":
            root.path = "vendor/pack/api.go"
        case "partial":
            leaf.elided = True
        case "local receiver":
            query = "pack := local. " + query
        case "typed receiver":
            query = "var pack Handler. " + query
        case "multi binding":
            query = "pack, ok := handlers[key]. " + query
        case "typed binding":
            query = "var pack, other Handler. " + query
        case "more arguments":
            query = _QUERY.replace("(src)", "(src, option)")
        case "loop receiver":
            collect.body = collect.body.replace("for i, item", "for i, out").replace(
                "readOne[E](item)", "readOne[E](out[0])"
            )
        case "loop local":
            collect.body = collect.body.replace("v, err :=", "out := items(x); v, err :=")
        case "loop declaration":
            collect.body = collect.body.replace("v, err :=", "var out []E; v, err :=")
        case "paths":
            query = "Where is pack.Entries(src) defined?"
        case "other package":
            query = _QUERY.replace("pack.", "other.")
        case "unrelated qualifier":
            root.body = root.body.replace("return entries", "return other.entries")
        case "alias":
            root.body = root.body.replace("entries[int](x)", "entries[int](other)")
        case "missing type":
            helper.body = helper.body.replace("[T Number]", "")
        case "wrong declaration":
            helper.body = helper.body.replace("func entries", "func Entries")
        case "type argument changed":
            helper.body = helper.body.replace("collect[T]", "collect[bool]")
        case "overloaded":
            helper.body = helper.body.replace("x any", "x, other any")
        case "returned closure":
            helper.body = helper.body.replace("collect[T](x)", "func() { return collect[T](x) }()")
        case "shadow":
            helper.body = helper.body.replace("result, err", "type collect[T any] []T; result, err")
        case "not returned":
            root.body = root.body.replace(
                "return entries[int](x)", "entries[int](x); return nil, nil"
            )
        case "cycle":
            collect.body = collect.body.replace("readOne[E]", "entries[E]")
        case "only discarded":
            helper.body = helper.body.replace("result, err", "_, err")
        case "nonlocal":
            helper.body = helper.body.replace("collect[T]", "another.collect[T]")
        case "logging":
            helper.body = helper.body.replace("return result, nil", "log(result); return nil, nil")
        case "unsupported role":
            leaf.kind = "class_skeleton"
        case _:
            pytest.fail("unhandled fixture")
    assert await place_related(st, rows, query, hidden) is rows
    assert not st.body_group and not st.direct_sources

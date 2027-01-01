"""A direct return can explain a single named call on the first search page."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.search import script_bindings
from server.code.app.search.ranked_calls import place_ranked_calls
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.domain.extract.chunker import chunk_file
from server.code.domain.extract.lang_go import parse_go
from server.code.domain.extract.lang_rust import parse_rust
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.units import CodeUnit, budget_units, unit_from_chunk
from tests.unit.test_code_ranked_calls import _order as _rank
from tests.unit.test_code_related_methods import _state
from tests.unit.test_code_search_called_helpers import _Packets, _row

_QUERY = "What does openView(data) return when the input is empty?"
_SOURCES = {
    "py": (
        "def openView(data):\n    return render(data)\n",
        "def render(x):\n    if x is None:\n        return 'missing'\n    return x or 'empty'\n",
    ),
    "go": (
        "func openView(data int) int {\n    return render(data)\n}\n",
        "func render(x int) int {\n    return x + 7\n}\n",
    ),
    "rs": (
        "fn openView(data: i32) -> i32 {\n    render(data)\n}\n",
        "fn render(x: i32) -> i32 {\n    x + 7\n}\n",
    ),
    "ts": (
        "function openView(data: number) {\n  if (!data) return 0;\n  return render(data);\n}\n",
        "function render(x: number) {\n  return x || 7;\n}\n",
    ),
}


def _case(lang: str = "py", caller: str = "") -> tuple[_Packets, _SearchState, list[CodeUnit]]:
    repo = _Packets()
    path = "src/view.rs" if lang == "rs" else f"lib/view.{lang}"
    root, helper = _SOURCES[lang]
    module = {"rs": "crate::view", "go": "/.view"}.get(lang, "lib.view")
    repo.defs = [
        _row(f"{module}::openView", 1, caller or root, path),
        _row(f"{module}::render", 12, helper, path),
    ]
    repo.calls = [(0, 1, 3 if lang == "ts" else 2)]
    spare = [
        _row(
            f"other::unrelatedExample{i}",
            1,
            f"def unrelatedExample{i}(data):\n    if not data:\n        return 'no data supplied'\n    return data.strip()\n",
            f"other/example_{i}.py",
        )
        for i in range(6)
    ]
    # A shorter unrelated function can take the space needed for the helper.
    spare[0] = _row(
        "other::formatLabel",
        1,
        "def formatLabel(text):\n    return text.strip() if text else 'No label'\n",
        "other/labels.py",
    )
    rows = [
        unit_from_chunk(r).model_copy(update={"score": 1 / i, "via": "both"})
        for i, r in enumerate([repo.defs[0], *spare, repo.defs[1]], 1)
    ]
    st = _state()
    st.model = "fake-embed"
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    st.definition_rows = [repo.defs[0]]
    st.work["named_definitions"] = 1
    return repo, st, rows


@contextmanager
def _pinned(repo: _Packets) -> Iterator[None]:
    path = repo.defs[0]["path"]
    with patch.object(script_bindings, "verified_sources", return_value={path: repo.source(path)}):
        yield


async def _order(
    repo: _Packets,
    st: _SearchState,
    rows: list[CodeUnit],
    query: str,
    depth: int,
) -> list[CodeUnit]:
    with _pinned(repo):
        return await _rank(repo, st, rows, query, depth)


@pytest.mark.parametrize(
    ("lang", "suffix"),
    [
        ("py", "\ntry:\n    from ._native import render\nexcept ImportError:\n    pass\n"),
        ("py", "\nrender = cache(render)\n"),
        ("ts", "\nrender = require('./layout');\n"),
    ],
)
async def test_do_not_offer_a_replaced_helper(lang: str, suffix: str) -> None:
    repo, st, rows = _case(lang)
    repo.suffix = suffix
    assert await _order(repo, st, rows, _QUERY, 5) == rows
    assert not st.body_group


@pytest.mark.parametrize("lang", _SOURCES)
async def test_first_page_keeps_the_final_return_and_its_helper(lang: str) -> None:
    repo, st, rows = _case(lang)
    order = await _order(repo, st, rows, _QUERY, 5)
    assert order[:4] == rows[:4]
    assert order[4].unit_id == rows[-1].unit_id
    assert st.body_group == (rows[0].unit_id, rows[-1].unit_id)
    assert [u.score for u in order] == [u.score for u in rows]
    for mode in ("auto", "none"):
        assert (
            budget_units(order[:5], 0, bodies=mode)[1] <= budget_units(rows[:5], 0, bodies=mode)[1]
        )


@pytest.mark.parametrize("lang", ["py", "ts"])
async def test_both_function_bodies_must_match_the_pinned_module(lang: str) -> None:
    repo, st, rows = _case(lang)
    root = rows[0]
    source = repo.source(root.path).replace(b"data", b"input")
    with patch.object(
        script_bindings, "verified_sources", return_value={root.path: source}
    ) as read:
        assert await _rank(repo, st, rows, _QUERY, 5) == rows
    read.assert_awaited_once()
    assert not st.body_group


@pytest.mark.parametrize("variable", [False, True])
async def test_a_go_function_variable_can_be_reassigned_in_init(variable: bool) -> None:
    repo, st, rows = _case("go")
    path = "lib/view.go"
    declaration = "var render = func" if variable else "func render"
    source = (
        "package view\n"
        "func openView(data int) int {\n    return render(data)\n}\n"
        f"{declaration}(x int) int {{ return x + 7 }}\n"
    )
    if variable:
        source += "func init() { render = func(x int) int { return 0 } }\n"
    parsed = parse_go(path, source.encode())
    chunks = [
        c
        for c in chunk_file(parsed)
        if c.kind == "function" and c.scope.endswith(("::openView", "::render"))
    ]
    assert len(chunks) == 2
    repo.defs = [_row(c.scope, c.start_line, c.content, path) for c in chunks]
    repo.calls = [(0, 1, 3)]
    for i, row in zip((0, -1), repo.defs, strict=True):
        rows[i] = unit_from_chunk(row, score=rows[i].score).model_copy(update={"via": "both"})
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    st.definition_rows = [repo.defs[0]]
    order = await _order(repo, st, rows, _QUERY, 5)
    if variable:
        assert order == rows
        assert not st.body_group and not st.work.get("called_helpers_reads")
    else:
        assert order[4].unit_id == rows[-1].unit_id


async def test_a_bare_import_is_not_an_associated_rust_method() -> None:
    repo, st, rows = _case("rs")
    path = rows[0].path
    source = """use crate::layout::render;
struct View;
impl View {
    fn openView(data: i32) -> i32 {
        render(data)
    }
    fn render(&self) -> i32 { 42 }
}
"""
    lines = source.splitlines(keepends=True)
    symbols = [s for s in parse_rust(path, source.encode()).symbols if s.kind == "function"]
    assert [s.name for s in symbols] == ["openView", "render"]
    repo.defs = [
        _row(s.qualified_name, s.start_line, "".join(lines[s.start_line - 1 : s.end_line]), path)
        for s in symbols
    ]
    repo.calls = [(0, 1, 5)]
    for i, row in zip((0, -1), repo.defs, strict=True):
        rows[i] = unit_from_chunk(row, score=rows[i].score).model_copy(update={"via": "both"})
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    st.definition_rows = [repo.defs[0]]
    order = await _order(repo, st, rows, _QUERY, 5)
    assert order == rows
    assert not st.body_group and not st.work.get("called_helpers_reads")


@pytest.mark.parametrize("prop", ["module.exports.render", "exports.render"])
async def test_a_bare_call_does_not_use_a_property_of_the_module(prop: str) -> None:
    repo, st, rows = _case("ts")
    path = "lib/view.js"
    source = (
        "const { render } = require('./layout');\n"
        "function openView(data) {\n"
        "  if (!data) data = '';\n"
        "  return render(data);\n"
        "}\n"
        f"{prop} = function(data) {{\n"
        "  return data || 'empty';\n"
        "};\n"
    )
    parsed = parse_typescript(path, source.encode())
    chunks = [c for c in chunk_file(parsed) if c.kind == "function"]
    assert [c.scope for c in chunks] == ["lib.view::openView", "lib.view::render"]
    repo.defs = [_row(c.scope, c.start_line, c.content, path) for c in chunks]
    repo.calls = [(0, 1, 4)]
    for i, row in zip((0, -1), repo.defs, strict=True):
        rows[i] = unit_from_chunk(row, score=rows[i].score).model_copy(update={"via": "both"})
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    st.definition_rows = [repo.defs[0]]
    order = await _order(repo, st, rows, _QUERY, 5)
    assert order == rows
    assert not st.body_group and not st.work.get("called_helpers_reads")


async def test_direct_return_keeps_the_cursor_order_and_page_budget() -> None:
    repo, st, rows = _case()
    order = await _order(repo, st, rows, _QUERY, 5)
    assert order[4].symbol.endswith("::render")
    assert st.result.pool == order
    for depth in (1, 4, 8):
        other, retry, same = _case()
        assert await _order(other, retry, same, _QUERY.replace(" ", "\n"), depth) == order
    cards, reserved = budget_units(order[:5], 0, bodies="none")
    cap = max(reserved, budget_units([order[0], *cards[1:4], order[4]], 0)[1])
    assert budget_units(order[:5], cap)[0][4].elided
    await _serve_page(
        cast(Any, repo),
        "acme",
        "code-packets",
        st,
        order,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_QUERY,
    )
    assert st.result.tokens_returned <= cap
    assert st.result.units[0].body and st.result.units[4].body


@pytest.mark.parametrize(
    "body",
    [
        "def openView(data, render):\n    return render(data)\n",
        "def openView(data):\n    return data.render(data)\n",
        "def openView(data):\n    return render(data) + 1\n",
        "def openView(data):\n    return 'return render(data)'\n",
        "def openView(data):\n    def inner():\n        return render(data)\n    return inner\n",
        "def openView(data):\n    if data: return other(data)\n    return render(data)\n",
    ],
)
async def test_only_a_direct_call_on_the_return_path_qualifies(body: str) -> None:
    repo, st, rows = _case(caller=body)
    repo.calls = [(0, 1, body[: body.index("render(")].count("\n") + 1)]
    with _pinned(repo):
        assert (
            await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, [])
            is rows
        )
    assert not st.body_group


@pytest.mark.parametrize(
    "problem",
    [
        "ambiguous",
        "stale",
        "source",
        "site",
        "weak",
        "cost",
        "card",
        "dependency",
        "owner",
        "split",
    ],
)
async def test_the_helper_needs_one_live_target_and_room_on_the_page(problem: str) -> None:
    repo, st, rows = _case()
    edges = await repo.edges_for_symbols(
        "acme",
        "code-packets",
        [rows[0].symbol],
        direction="callees",
        edge_kinds=["calls"],
        with_revision=True,
        limit=10,
    )
    duplicates = []
    match problem:
        case "ambiguous":
            edges.append(dict(edges[0], tier="scip", to_symbol_id="other"))
        case "stale":
            edges[0]["indexed_commit"] = "d" * 40
        case "source":
            repo.defs[1]["content"] = rows[-1].body.replace("empty", "blank")
        case "site":
            edges[0]["site_ranges"] = [(0, 2)]
        case "weak":
            edges[0]["confidence"] = 0.8
        case "cost":
            rows[4].body = "pass\n"
        case "card":
            rows[-1].signature = "long" * 100
        case "dependency":
            rows[-1].body = repo.defs[-1]["content"] = rows[-1].body.replace("'empty'", "DEFAULT")
            rows[4].symbol = "lib.view::DEFAULT"
        case "owner":
            rows[-1].symbol = "lib.view::Other::render"
        case "split":
            duplicates = [rows[-1].model_copy(update={"unit_id": "more"})]
    read = AsyncMock(return_value=edges)
    with _pinned(repo), patch.object(repo, "edges_for_symbols", read):
        assert (
            await place_ranked_calls(
                cast(Any, repo), "acme", "code-packets", st, rows, _QUERY, duplicates
            )
            is rows
        )
    assert not st.body_group
    if problem in ("cost", "card", "dependency", "owner", "split"):
        read.assert_not_awaited()
    else:
        read.assert_awaited_once()

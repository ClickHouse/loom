"""Use live call sites only when the last hop answers another part of the question."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from server.code.app.search.ranked_calls import place_ranked_calls
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_related_methods import _state
from tests.unit.test_code_search_called_helpers import _Packets, _row

_DIRECT = "I call openView(data, draw=paint) with source.read() returning zero. What does the callback receive?"
_REPEAT = "I call openView(data) with an empty packet. What does it return for an empty header?"


def _case(*, two: bool = False, lang: str = "ts") -> tuple[_Packets, _SearchState, list[CodeUnit]]:
    repo = _Packets()
    if two:
        sources = [
            ("openView", "function openView(data) {\n  return project(data);\n}\n"),
            (
                "project",
                "function project(d) {\n  if (!d) return header(0);\n  return header(d.length);\n}\n",
            ),
            ("header", "function header(n) {\n  return n ? 'full' : 'empty';\n}\n"),
        ]
        repo.calls = [(0, 1, 2), (1, 2, 12), (1, 2, 13)]
    else:
        sources = [
            ("openView", "function openView(data, draw) {\n  return wrap(data, draw);\n}\n"),
            ("wrap", "function wrap(source, cb) {\n  return () => cb(source.read() + 1);\n}\n"),
        ]
        if lang == "py":
            sources = [
                ("openView", "def openView(data, draw):\n    return wrap(data, draw)\n"),
                ("wrap", "def wrap(source, cb):\n    return lambda: cb(source.read() + 1)\n"),
            ]
        repo.calls = [(0, 1, 2)]
    path = f"lib/panel.{lang}"
    repo.defs = [
        _row(f"lib.panel::{name}", 10 * i + 1, text, path) for i, (name, text) in enumerate(sources)
    ]
    spare = [
        _row(f"aux::extra{i}", 1, f"function extra{i}() {{ return 3; }}\n", f"aux/{i}.ts")
        for i in range(6)
    ]
    ordered = [
        *spare[: 4 - len(sources)],
        *repo.defs[:-1],
        *spare[4 - len(sources) :],
        repo.defs[-1],
    ]
    rows = [
        CodeUnit(
            unit_id=str(r["chunk_id"]),
            path=r["path"],
            kind="function",
            start_line=r["start_line"],
            end_line=r["end_line"],
            symbol=r["scope"],
            body=r["content"],
            score=1 / rank,
            vector_rank=rank,
            lexical_rank=rank + 1,
            via="both",
        )
        for rank, r in enumerate(ordered, 1)
    ]
    st = _state()
    st.ranked_symbols = {u.unit_id: [u.symbol] for u in rows}
    return repo, st, rows


async def _order(
    repo: _Packets, st: _SearchState, rows: list[CodeUnit], question: str, depth: int
) -> list[CodeUnit]:
    return await _order_window(
        cast(Any, repo),
        "acme",
        "code-packets",
        st,
        rows,
        query=question,
        top_k=depth,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )


@pytest.mark.parametrize(("two", "lang"), [(False, "ts"), (True, "ts"), (False, "py")])
@pytest.mark.parametrize("depth", [1, 2, 4, 5, 8])
async def test_verified_path_keeps_the_prefix_and_pool(
    two: bool, lang: str, depth: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    repo, st, rows = _case(two=two, lang=lang)
    question = _REPEAT if two else _DIRECT
    order = await _order(repo, st, rows, question, depth)
    assert order[:3] == rows[:3]
    assert [u.symbol for u in order] == [u.symbol for u in rows[:3] + rows[-1:] + rows[3:-1]]
    assert [u.score for u in order] == [u.score for u in rows]
    assert order[3].lexical_rank == rows[-1].lexical_rank
    assert st.result.pool == order
    assert st.body_group == tuple(u.unit_id for u in order[1 if two else 2 : 4])
    assert repo.reads == [r["scope"] for r in repo.defs[:-1]]


@pytest.mark.parametrize("separator", ["  ", "\n", "\t"])
async def test_cursor_retry_accepts_equivalent_whitespace(separator: str) -> None:
    repo, st, rows = _case(lang="py")
    rows.insert(0, rows.pop(2))
    st.definition_rows = [repo.defs[0]]
    st.work["named_definitions"] = 1
    question = "In my test a stub caller invokes the callback. " + _DIRECT
    first = await _order(repo, st, rows, question, 4)
    assert first[3].symbol == rows[-1].symbol
    retry = _state()
    retry.ranked_symbols = st.ranked_symbols
    retry.definition_rows = st.definition_rows
    retry.work["named_definitions"] = 1
    rest = await _order(repo, retry, rows, question.replace(" ", separator) + " ", 8)
    assert first[:4] + rest[4:] == first == rest
    assert st.body_group == retry.body_group


async def test_path_sources_fit_together_within_the_requested_budget() -> None:
    repo, st, rows = _case()
    order = await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _DIRECT, [])
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*cards[:2], *order[2:4], cards[4]]))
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
        question=_DIRECT,
    )
    assert sum(map(estimate_unit_tokens, st.result.units)) <= cap
    assert "source.read() + 1" in st.result.units[3].body
    assert st.result.units[2].body == rows[2].body


async def test_caller_in_the_input_can_invoke_the_callback() -> None:
    repo, st, rows = _case(lang="py")
    question = "In my test a stub caller invokes the callback. " + _DIRECT
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, question, []
    )
    assert order[3].symbol == rows[-1].symbol
    assert st.body_group == (rows[2].unit_id, rows[-1].unit_id)


@pytest.mark.parametrize("owner", ["other.panel", "other::panel", "other.panel.sub"])
async def test_match_the_entire_qualified_name(owner: str) -> None:
    repo, st, rows = _case(lang="py")
    question = _DIRECT.replace("openView", f"{owner}.openView")
    assert await _order(repo, st, rows, question, 5) == rows
    assert not repo.reads


@pytest.mark.parametrize("keyword", ["if", "while", "switch", "return", "catch"])
async def test_control_flow_does_not_supply_a_second_call(keyword: str) -> None:
    repo, st, rows = _case()
    question = f"What does openView(data) return {keyword} (data) is empty?"
    rows[-1].body = rows[-1].body.replace("source.read() + 1", f"{keyword} (source)")
    assert await _order(repo, st, rows, question, 5) == rows
    assert not repo.reads


@pytest.mark.parametrize(
    "body",
    [
        "def openView(data, wrap):\n    return wrap(data)\n",
        "def openView(data, cb):\n    wrap = cb; return wrap(data)\n",
        "def openView(data, cb):\n    return cb.wrap(data)\n",
    ],
)
async def test_a_local_binding_or_another_receiver_can_shadow_the_helper(body: str) -> None:
    repo, st, rows = _case(lang="py")
    rows[2].body = repo.defs[0]["content"] = body
    rows.insert(0, rows.pop(2))
    st.definition_rows = [repo.defs[0]]
    st.work["named_definitions"] = 1
    order = await _order(repo, st, rows, _DIRECT.replace("draw=paint", "paint"), 5)
    assert order == rows
    assert not st.body_group


@pytest.mark.parametrize("module", ["panel", "other", "invalid"])
async def test_explicit_package_import_can_supply_a_shorter_owner(module: str) -> None:
    repo, st, rows = _case(lang="py")
    seed = rows[2]
    seed.symbol = "lib.panel::Window::openView"
    st.ranked_symbols[seed.unit_id] = [seed.symbol]
    repo.defs[0]["scope"] = seed.symbol
    rows[5].path = "lib/__init__.py"
    rows[5].kind = "other"
    rows[5].symbol = ""
    rows[5].body = (
        f"from .{module} import Window\n" if module != "invalid" else "from . import Window(\n"
    )
    question = _DIRECT.replace("openView", "lib.Window.openView")
    order = await place_ranked_calls(
        cast(Any, repo), "acme", "code-packets", st, rows, question, []
    )
    if module == "panel":
        assert order[3].symbol == rows[-1].symbol
    else:
        assert order is rows
        assert not repo.reads


@pytest.mark.parametrize(
    "query",
    [
        "How does openView(data) work?",
        "Where is openView defined when source.read() fails?",
        "Which tests cover openView(data) and source.read()?",
        "Which functions call openView(data) after source.read() fails?",
        "What happens on openView(data)? Show all callers of source.read().",
        "What does other(data) return when source.read() fails?",
        "What does other.openView(data) return when source.read() fails?",
        "Which caller invokes openView(data) when source.read() fails?",
    ],
)
async def test_unrelated_or_location_requests_do_not_read_the_graph(query: str) -> None:
    repo, st, rows = _case()
    assert (
        await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, query, [])
        is rows
    )
    assert not repo.reads


@pytest.mark.parametrize(
    "condition",
    [
        "many",
        "split",
        "missing",
        "elided",
        "other_path",
        "single_leg",
        "partial",
        "history",
        "picked",
        "duplicate",
        "wrong_scope",
        "namesake",
        "group",
        "reranked",
        "one_site",
        "unnamed_input",
    ],
)
async def test_only_unambiguous_complete_hits_participate(condition: str) -> None:
    repo, st, rows = _case(two=condition == "one_site")
    question = _REPEAT if condition == "one_site" else _DIRECT
    helper = rows[-1]
    duplicates = []
    match condition:
        case "many":
            st.ranked_symbols[helper.unit_id].append("copy")
        case "split":
            duplicates = [helper.model_copy(update={"unit_id": "chunk-copy"})]
        case "missing":
            del st.ranked_symbols[helper.unit_id]
        case "elided":
            helper.elided = True
        case "other_path":
            helper.path = "lib/other.ts"
        case "single_leg":
            helper.via = "lexical"
        case "partial":
            st.result.legs_timed_out = ["vector"]
        case "history":
            st.history_units = [rows[0]]
        case "picked":
            st.result.pick_confidence = "high"
        case "duplicate":
            rows.append(helper.model_copy(update={"unit_id": "another"}))
        case "wrong_scope":
            helper.namespace = "other"
        case "namesake":
            rows[5].symbol = "lib.another::openView"
        case "group":
            st.body_group = (rows[2].unit_id,)
        case "reranked":
            st.reranked = frozenset([rows[0].unit_id])
        case "one_site":
            repo.calls.pop()
        case "unnamed_input":
            question = question.replace("source.read()", "source.load()")
    assert (
        await place_ranked_calls(
            cast(Any, repo), "acme", "code-packets", st, rows, question, duplicates
        )
        is rows
    )
    assert not st.body_group or condition == "group"
    if condition != "one_site":
        assert not repo.reads


@pytest.mark.parametrize(
    "problem",
    [
        "stale",
        "tiers",
        "confidence",
        "extent",
        "missing",
        "limit",
        "timeout",
        "site",
        "other_line",
    ],
)
async def test_bad_or_unavailable_edges_leave_the_original_order(problem: str) -> None:
    repo, st, rows = _case()
    edge = (
        await repo.edges_for_symbols(
            "acme",
            "code-packets",
            [rows[2].symbol],
            direction="callees",
            edge_kinds=["calls"],
            with_revision=True,
            limit=10,
        )
    )[0]
    edges = [edge]
    match problem:
        case "stale":
            edge["indexed_commit"] = "d" * 40
        case "tiers":
            edges.append(dict(edge, tier="scip", to_symbol_id="other"))
        case "confidence":
            edge["confidence"] = 0.5
        case "extent":
            repo.defs[-1]["end_line"] += 1
        case "missing":
            edges.clear()
        case "limit":
            edges *= 100
        case "site":
            edge["line"] = 99
        case "other_line":
            edge["line"] = 1
    read = AsyncMock(return_value=edges, side_effect=TimeoutError if problem == "timeout" else None)
    with patch.object(repo, "edges_for_symbols", read):
        assert (
            await place_ranked_calls(cast(Any, repo), "acme", "code-packets", st, rows, _DIRECT, [])
            is rows
        )
    read.assert_awaited_once()
    assert not st.body_group

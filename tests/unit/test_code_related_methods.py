"""Keep a named method with its callees without replacing search results."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings

_QUERY = "What does tree.Count() return?"
_OWNER = "/.forest::Tree"


@pytest.mark.parametrize(
    ("question", "keep"),
    [
        ("How often will the message appear and where?", True),
        ("How many times is the warning printed, and where?", True),
        ("Where is the message defined?", False),
        ("Which file prints the warning and where?", False),
        ("Which method calls it and where?", False),
    ],
)
def test_an_output_destination_is_distinct_from_a_source_location(
    question: str, keep: bool
) -> None:
    from server.code.app.search.function_question import group_subject

    assert group_subject(question, _rows(), ("Count", "nodes")) is keep


def _state() -> _SearchState:
    return _SearchState(
        result=CodeSearchResult(),
        work={},
        model="m",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )


def _rows(method: str = "Count") -> list[CodeUnit]:
    rows = []
    for i, name in enumerate(["", "Plant", "Add", "Prune", "New", "nodes", method, "Old"]):
        code = f"func (t *Tree) {name}() int {{ return 7 }}\n"
        if not name:
            code = (
                "type Tree struct {\n" + "".join(f"    index{j} int\n" for j in range(80)) + "}\n"
            )
        elif name == method:
            code = (
                f"func (t *Tree) {name}() int {{\n"
                "    if t == nil {\n        return 0\n    }\n"
                "    size := t.nodes()\n"
                "    if size < 0 {\n        return 0\n    }\n"
                "    return size\n}\n"
            )
        rows.append(
            CodeUnit(
                unit_id=name or "Tree",
                path="tree.go",
                kind="function" if name else "class_skeleton",
                symbol=f"{_OWNER}::{name}" if name else _OWNER,
                start_line=100 * i + 1,
                end_line=100 * i + code.count("\n"),
                body=code,
                score=1 / (1 + i),
                via="both" if not i else "vector",
                vector_rank=i + 1,
            )
        )
    return rows


async def _order(
    st: _SearchState, ranked: list[CodeUnit], query: str = _QUERY, *, k: int = 5, plain: bool = True
) -> list[CodeUnit]:
    return await _order_window(
        cast(Any, Mock(spec_set=[])),
        "o",
        "ns",
        st,
        ranked,
        query=query,
        top_k=k,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=plain,
    )


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("Count", _QUERY),
        ("Find", 'I call tree.Find with ["file"]. What happens to the result?'),
    ],
)
async def test_the_type_leads_but_the_call_and_its_helper_get_the_space(
    name: str, query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows, st = _rows(name), _state()
    original = [u.model_copy() for u in rows]
    order = await _order(st, rows, query)
    assert rows == original
    assert [u.unit_id for u in order] == [
        "Tree",
        name,
        "nodes",
        "Plant",
        "Add",
        "Prune",
        "New",
        "Old",
    ]
    assert [u.score for u in order] == [u.score for u in rows]
    assert all(u == rows[u.vector_rank - 1].model_copy(update={"score": u.score}) for u in order)
    assert st.result.pool == order
    for k in (1, 3, 8):
        assert await _order(_state(), rows, query, k=k) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], *cards[1:]]))
    regular, _ = budget_units(order[:5], cap)
    assert regular[0] == order[0] and regular[1].elided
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
        question=query,
    )
    assert st.result.units[0].elided
    assert st.result.units[1:3] == order[1:3]
    assert st.result.tokens_returned <= cap


async def test_a_resolved_method_can_bring_its_helper_on_every_page_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows("CountAll")
    rows.insert(1, rows.pop(6).model_copy(update={"score": 0.9}))
    original = [u.unit_id for u in rows]
    for depth in (1, 2, 3, 5, 8):
        st = _state()
        st.definition_rows = [{"chunk_id": "CountAll", "kind": "function", "symbol_ids": ["s"]}]
        st.work["named_definitions"] = 1
        ordered = await _order(st, rows, "What does Tree.CountAll() return?", k=depth)
        assert [u.unit_id for u in ordered] == [
            "Tree",
            "CountAll",
            "nodes",
            "Plant",
            "Add",
            "Prune",
            "New",
            "Old",
        ]
        assert st.result.pool == ordered
        assert st.body_group == ("CountAll", "nodes")
        assert [u.unit_id for u in rows] == original


@pytest.mark.parametrize("decay", [0.0, 0.5])
@pytest.mark.parametrize("repeated", ["Prune", "nodes", "CountAll"])
async def test_unrelated_repeats_only_refill_after_the_same_distinct_prefix(
    monkeypatch: pytest.MonkeyPatch, decay: float, repeated: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    rows = _rows("CountAll")
    rows[0], rows[6] = rows[6], rows[0]
    rows[0].via = "both"
    for i, row in enumerate(rows):
        row.score = 1 / (i + 1)
    query = "What does tree.CountAll() return?"
    distinct = await _order(_state(), rows, query)
    assert distinct[1].unit_id == "nodes"
    extra = next(u for u in rows if u.unit_id == repeated).model_copy(
        update={"unit_id": "another", "score": 0.001}
    )
    pool = [*rows, extra]
    later = _state()
    later.result.page_offset = 3
    first = await _order(_state(), pool, query, k=3)
    retry = await _order(later, pool, query, k=len(pool))
    expected = distinct if repeated == "Prune" else rows
    assert first == expected
    assert retry == later.result.pool == [*expected, extra]
    assert first[:3] + retry[3:] == retry


@pytest.mark.parametrize("invalid", ["other_scope", "no_id", "reused_id", "repeated_id"])
async def test_refill_rows_cannot_alias_the_distinct_hits_or_cross_scopes(
    monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows = _rows()
    extra = rows[3].model_copy(update={"unit_id": "extra"})
    if invalid == "other_scope":
        extra.namespace = "other"
    if invalid == "no_id":
        extra.unit_id = ""
    if invalid == "reused_id":
        extra.unit_id = rows[4].unit_id
    pool = [*rows, extra]
    if invalid == "repeated_id":
        pool.append(extra.model_copy())
    assert await _order(_state(), pool) == rows
    assert await _order(_state(), pool, k=len(pool)) == pool


async def test_refills_do_not_move_a_call_if_a_later_name_can_disable_decay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows("CountAll")
    rows.append(rows[3].model_copy(update={"unit_id": "extra", "score": 0.001}))
    for size in (1, 5, len(rows)):
        question = "What does tree.CountAll() return?"
        ordinary = await _order(_state(), rows, question, k=size, plain=False)
        assert await _order(_state(), rows, question, k=size) == ordinary


@pytest.mark.parametrize(
    "query,second",
    [
        ("What does tree.CountAll() return?", "Plant"),
        ("How are tree nodes counted?", "Add"),
    ],
)
async def test_a_high_scoring_repeat_stays_behind_the_distinct_hits_after_file_decay(
    monkeypatch: pytest.MonkeyPatch, query: str, second: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows("CountAll")
    for i, row in enumerate(rows):
        row.score = 1 - i / 20
    rows[2].path = "other.go"
    rows.insert(1, rows[0].model_copy(update={"unit_id": "repeat", "score": 0.99}))
    retry = await _order(_state(), rows, query, k=len(rows))
    assert retry[1].unit_id == second
    assert retry[-1].unit_id == "repeat"
    for depth in range(1, len(rows)):
        first = await _order(_state(), rows, query, k=depth)
        assert first[:depth] == retry[:depth]


async def test_an_explicit_second_method_keeps_its_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows, st = _rows(), _state()
    rows[0], rows[6] = rows[6], rows[0]
    rows[0].via = "both"
    st.definition_rows = [{"chunk_id": "Plant", "kind": "function", "symbol_ids": ["s"]}]
    st.work["named_definitions"] = 1
    order = await _order(st, rows, _QUERY + " What if I also use Plant?")
    assert [u.unit_id for u in order[:3]] == ["Count", "Plant", "nodes"]


@pytest.mark.parametrize("size", [2, 3, 5, 6])
@pytest.mark.parametrize(
    "query",
    [
        "What does Plant do with the result of tree.Count()?",
        "What does tree.Count() return? Explain how Plant uses the result.",
        "Explain how Plant uses the result. What does tree.Count() return?",
    ],
)
async def test_a_named_caller_cannot_fall_off_a_requested_page(
    monkeypatch: pytest.MonkeyPatch, size: int, query: str
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows()
    rows[1].body = "func (tree *Tree) Plant() int { return tree.Count() + 1 }\n"
    rows[size - 1], rows[1] = rows[1], rows[size - 1]
    for i, row in enumerate(rows):
        row.score = 1 / (i + 1)
    first = await _order(_state(), rows, query, k=size)
    retry = await _order(_state(), rows, query, k=8)
    assert first[size - 1].unit_id == "Plant"
    assert [row.unit_id for row in first[:size] + retry[size:]] == [row.unit_id for row in rows]


async def test_a_later_named_method_cannot_change_the_served_prefix_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", 0.5)
    rows = _rows("CountAll")
    for row, score in zip(rows, [1, 0.5, 0.4, 0.35, 0.2, 0.15, 0.1, 0.05], strict=True):
        row.score = score
    for row in rows[2:5]:
        row.path = row.unit_id + ".go"
    query = "What does tree.CountAll() return? What if I also use Plant?"
    first = await _order(_state(), rows, query, k=5)
    retry = await _order(_state(), rows, query, k=8)
    served = [u.unit_id for u in first[:5] + retry[5:]]
    assert sorted(served) == sorted(u.unit_id for u in rows)


@pytest.mark.parametrize(
    "case",
    [
        "modified",
        "reranked",
        "picked",
        "partial",
        "constrained",
        "symbol",
        "fanout",
        "foreign",
        "duplicate",
        "missing",
        "stale",
        "prior",
        "weak",
        "history",
        "other_definition",
        "caller",
        "helper_caller",
        "file",
    ],
)
async def test_only_plain_unambiguous_questions_can_change_the_window(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.search_fanout import FANOUT_MEMBER

    monkeypatch.setattr(settings, "code_search_file_saturation", 0.0)
    rows, st = _rows(), _state()
    query = _QUERY
    if case == "reranked":
        st.reranked = frozenset({"Tree"})
    if case == "picked":
        st.result.pick_confidence = "high"
    if case == "partial":
        st.result.legs_timed_out = ["lexical"]
    if case == "constrained":
        st.constrained = True
    if case == "symbol":
        st.shape = "symbol"
    if case == "foreign":
        rows[-1].namespace = "other"
    if case == "duplicate":
        rows[-1].unit_id = "nodes"
    if case == "missing":
        rows[5].unit_id = ""
    if case == "stale":
        rows.append(rows[5].model_copy(update={"unit_id": "another"}))
    if case == "prior":
        st.result.score_explanation_extra = "picked"
    if case == "weak":
        st.result.retrieval_risk = "medium"
    if case == "history":
        st.history_section = {"items": [1]}
    if case == "other_definition":
        st.definition_rows = [{"chunk_id": "Old", "symbol_ids": ["s"], "kind": "function"}]
        st.work["named_definitions"] = 1
    if case == "caller":
        query = "What wraps tree.Count()?"
    if case == "helper_caller":
        query = "What does tree.Count() return? When is nodes called?"
    if case == "file":
        query = "Which file declares tree.Count()?"
    token = FANOUT_MEMBER.set(case == "fanout")
    try:
        assert await _order(st, rows, query, plain=case != "modified") == rows[:8]
        assert st.result.pool == rows[:8]
    finally:
        FANOUT_MEMBER.reset(token)

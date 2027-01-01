"""Compare Java methods without displacing resolved types or constructors."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import Mock

import pytest

from server.code.app.search.related_methods import place_related
from server.code.app.search.serve import _serve_page
from server.code.app.search.state import CodeSearchResult, _SearchState
from server.code.app.search.window import _order_window
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

_QUERY = "I call weight() on TreeBranch and TreeLeaf. Is the result the same?"
_REPO = cast(Any, Mock(spec_set=[]))


def _state(*indices: int) -> _SearchState:
    st = _SearchState(
        result=CodeSearchResult(),
        work={"named_definitions": len(indices)},
        model="m",
        scope=None,
        constrained=False,
        shape="issue",
        legs_mode="hybrid",
        run_lexical=True,
        run_vector=True,
        fusion_signals=True,
    )
    st.definition_rows = [
        {"chunk_id": i, "kind": "function" if i == 2 else "class_skeleton", "symbol_ids": [str(i)]}
        for i in indices
    ]
    return st


def _unit(i: int, owner: str, method: str = "") -> CodeUnit:
    code = (
        f"public int {method}() {{\n"
        "    int weight = 1;\n"
        "    for (var item : items) {\n"
        "        weight += item.weight();\n"
        "    }\n"
        f"    return weight + {i};\n}}\n"
    )
    if method == owner:
        code = f"public {owner}() {{}}\n"
    if not method:
        fields = "".join(f"    int field{n};\n" for n in range(90))
        code = f"class {owner} {{\n{fields}}}\n"
    start = 100 * i
    return CodeUnit(
        unit_id=str(i),
        path=f"pkg/{owner}.java",
        kind="function" if method else "class_skeleton",
        symbol=f"pkg.{owner}::{owner}" + (f".{method}" if method else ""),
        start_line=start,
        end_line=start + code.count("\n") - 1,
        body=code,
        score=1 / i,
        via="both",
        vector_rank=i,
        lexical_rank=10 + i,
    )


def _rows() -> list[CodeUnit]:
    return [
        _unit(1, "TreeBranch"),
        _unit(2, "TreeBranch", "TreeBranch"),
        _unit(3, "TreeLeaf"),
        _unit(4, "Tree"),
        _unit(5, "TreeBranch", "weight"),
        _unit(6, "TreeBranch", "measure"),
        _unit(7, "TreeLeaf", "weight"),
        _unit(8, "Root", "weight"),
    ]


async def _order(st: _SearchState, rows: list[CodeUnit], k: int) -> list[CodeUnit]:
    return await _order_window(
        _REPO,
        "org",
        "ns",
        st,
        rows,
        query=_QUERY,
        top_k=k,
        path_prefix="",
        sort_by="score",
        min_fan_in=0,
        exclude_unit_ids=None,
        allow_forwarded=True,
    )


@pytest.mark.parametrize("indices", [(), (1,), (1, 2), (2, 3)])
async def test_both_named_implementations_fit_beside_the_pinned_outlines(
    indices: tuple[int, ...],
) -> None:
    rows = _rows()
    st = _state(*indices)
    order = await _order(st, rows, 5)
    assert rows == _rows()
    assert [u.unit_id for u in order] == ["1", "2", "3", "5", "7", "4", "6", "8"]
    assert st.body_group == ("5", "7")
    assert [u.score for u in order] == [u.score for u in rows]
    assert all(u == rows[int(u.unit_id) - 1].model_copy(update={"score": u.score}) for u in order)
    assert st.result.pool == order
    for k in (1, 3, 4, 8):
        assert await _order(_state(*indices), rows, k) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], *cards[1:]]))
    regular, _ = budget_units(order[:5], cap)
    assert regular[0].body and regular[4].elided
    await _serve_page(
        _REPO,
        "org",
        "ns",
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
    assert len(st.result.units) == 5
    for i in (3, 4):
        assert st.result.units[i].body == order[i].body


@pytest.mark.parametrize("article", ["the second", "this", "that"])
async def test_one_receiver_can_supply_two_calls(article: str) -> None:
    rows = _rows()
    st = _state(1, 2)
    question = f"On TreeBranch I call measure() then weight(). What does {article} call return?"
    result = await place_related(st, rows, question, [])
    assert result[:3] == rows[:3]
    assert st.body_group == ("5", "6")
    assert {u.unit_id for u in result} == {u.unit_id for u in rows}


@pytest.mark.parametrize("outline", ["first_page", "later", "absent"])
async def test_the_other_receiver_can_have_a_weaker_match(outline: str) -> None:
    rows = _rows()
    rows[6] = _unit(7, "TreeLeaf", "measure").model_copy(update={"via": "vector"})
    if outline != "first_page":
        rows[2] = _unit(3, "Root")
    if outline == "later":
        rows[7] = _unit(8, "TreeLeaf")
    question = "What does weight() on TreeBranch return compared with measure() on TreeLeaf?"
    st = _state(1, 2)
    assert await place_related(st, rows, question, []) is rows
    assert not st.body_group


async def test_a_second_setup_call_cannot_be_replaced_by_a_better_ranked_namesake() -> None:
    rows = _rows()
    rows[5] = _unit(6, "TreeLeaf", "measure").model_copy(update={"via": "vector"})
    question = (
        "I call weight() on TreeBranch then measure() on TreeLeaf. "
        "What does the second call return?"
    )
    st = _state(1, 2)
    assert await place_related(st, rows, question, []) is rows
    assert not st.body_group


@pytest.mark.parametrize("receiver", ["TreeLeaf", "Leaf", "Node"])
async def test_an_unmatched_receiver_is_still_named(receiver: str) -> None:
    rows = _rows()
    rows[2] = _unit(3, "Trunk")
    rows[6] = _unit(7, "Trunk", "measure")
    question = (
        f"I call weight() on TreeBranch then measure() on {receiver}. "
        "What does the second call return?"
    )
    st = _state(1, 2)
    assert await place_related(st, rows, question, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "question",
    [
        "Is weight() on TreeBranch and TreeLeaf called by Root?",
        "I call weight() on TreeBranch and TreeLeaf. Does Root call them?",
        "I call weight() on TreeBranch and TreeLeaf. Does Root call one of them?",
        "I call weight() on TreeBranch and TreeLeaf. Does Root call the same method?",
        "I call weight() on TreeBranch and TreeLeaf. Can Root invoke one?",
        "I call weight() on TreeBranch and TreeLeaf. Does Root delegate to either of them?",
        "I call weight() on TreeBranch and TreeLeaf. What does weight() on Root return?",
        "I call TreeBranch.weight() and TreeLeaf.weight(). What does Root do afterward?",
        "I call weight() on TreeBranch and TreeLeaf. Is collect still needed?",
        "I call weight() on Root, TreeBranch and TreeLeaf. Is the result the same?",
        "I call weight() on TreeBranch and TreeLeaf. Does another class delegate to either of them?",
        "I call weight() on TreeBranch and TreeLeaf. How does TreeBranch get constructed?",
        "I call weight() on TreeBranch and TreeLeaf. How do I set up a new TreeBranch?",
        "Does the wrapper cache weight() on TreeBranch and TreeLeaf?",
        "Does the wrapper cache the result of weight() on TreeBranch and TreeLeaf?",
        "What does the adapter return after weight() on TreeBranch and TreeLeaf?",
        "Does my helper combine weight() on TreeBranch and TreeLeaf?",
        "Is the result the same when another wrapper transforms weight() on TreeBranch and TreeLeaf?",
        "Is weight() on TreeBranch and TreeLeaf ever invoked inside Root?",
    ],
)
async def test_a_question_about_the_caller_keeps_the_original_hits(question: str) -> None:
    rows = _rows()
    rows[3] = _unit(4, "Root", "collect")
    st = _state(1, 2)
    assert await place_related(st, rows, question, []) is rows
    assert not st.body_group


async def test_a_third_receiver_cannot_be_discarded_when_only_its_outline_matched() -> None:
    rows = _rows()
    rows[-1] = _unit(8, "Root")
    question = "I call weight() on Root, TreeBranch and TreeLeaf. Is the result the same?"
    assert await place_related(_state(), rows, question, []) is rows


async def test_a_library_in_the_introduction_is_not_an_extra_receiver() -> None:
    rows = _rows()
    rows[-1] = _unit(8, "Forest")
    st = _state()
    await place_related(st, rows, "In Forest, " + _QUERY, [])
    assert st.body_group == ("5", "7")


@pytest.mark.parametrize("source", ["outline", "method", "absent"])
async def test_a_leading_type_can_receive_the_first_call(source: str) -> None:
    rows = _rows()
    rows[6] = _unit(7, "TreeLeaf", "measure").model_copy(update={"via": "vector"})
    if source != "outline":
        rows[2] = _unit(3, "Root")
    if source == "absent":
        rows.pop(6)
    question = "In TreeLeaf, I call measure() and in TreeBranch I call weight(). What does the first call return?"
    state = _state(1, 2)
    assert await place_related(state, rows, question, []) is rows
    assert not state.body_group


@pytest.mark.parametrize(
    "subject", ["What does weight() on Root return?", "Root returns the same result?"]
)
async def test_two_qualified_calls_cannot_identify_a_missing_subject(subject: str) -> None:
    rows = _rows()[:-1]
    question = f"I call TreeBranch.weight() and TreeLeaf.weight(). {subject}"
    state = _state(1, 2)
    assert await place_related(state, rows, question, []) is rows
    assert not state.body_group


@pytest.mark.parametrize("argument", ["Node", "Pair<Node, Value>", "pkg.Node"])
async def test_a_generic_argument_is_not_another_receiver(argument: str) -> None:
    rows = _rows()
    rows[-1] = _unit(8, "Node")
    st = _state()
    query = f"Is weight() the same on TreeBranch<{argument}> and TreeLeaf<{argument}>?"
    await place_related(st, rows, query, [])
    assert st.body_group == ("5", "7")


async def test_both_qualified_calls_keep_their_owners() -> None:
    st = _state(1, 2)
    rows = _rows()
    question = "What does TreeBranch.weight() return compared with TreeLeaf.weight()?"
    result = await place_related(st, rows, question, [])
    assert result[:3] == rows[:3]
    assert st.body_group == ("5", "7")


@pytest.mark.parametrize(
    "question",
    [
        "Is weight() the same on TreeBranch and TreeLeaf?",
        "Is weight() the same on TreeBranch<Node> and TreeLeaf<Node>?",
        "I use new TreeBranch(). Is weight() the same on TreeBranch and TreeLeaf?",
        "I use new TreeBranch<Node>(). Is weight() the same on TreeBranch and TreeLeaf?",
    ],
)
async def test_a_type_in_the_question_still_names_the_receiver(question: str) -> None:
    rows = _rows()
    st = _state(1, 2)
    order = await place_related(st, rows, question, [])
    assert st.body_group == ("5", "7")
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], *cards[1:]]))
    await _serve_page(
        _REPO,
        "org",
        "ns",
        st,
        order,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=question,
    )
    assert [u.body for u in st.result.units[3:]] == [rows[i].body for i in (4, 6)]


async def test_a_qualified_receiver_keeps_its_own_slot() -> None:
    rows = _rows()
    rows[2], rows[3] = rows[3], rows[2]
    query = "What does TreeBranch.weight() return compared with TreeLeaf.weight()?"
    assert await place_related(_state(), rows, query, []) is rows


@pytest.mark.parametrize("close", ["", "}", 'System.out.println("}"); }', "/* } */ }", "} // }"])
async def test_the_last_visible_brace_must_close_the_method(close: str) -> None:
    rows = _rows()
    body = "public int weight() {\n    if (flag) {\n        observe();\n    " + close + "\n"
    rows[6] = rows[6].model_copy(update={"body": body, "end_line": 703})
    assert await place_related(_state(), rows, _QUERY, []) is rows


async def test_a_middle_chunk_can_contain_a_call_inside_a_complete_block() -> None:
    rows = _rows()
    body = (
        f"{continuation_prefix('//')}public int weight() {{\n"
        "if (item.weight() > 0) {\n    observe();\n}\n"
    )
    rows[6] = rows[6].model_copy(update={"body": body, "end_line": 702})
    assert await place_related(_state(), rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "question",
    [
        "On TreeBranch and TreeLeaf, where is weight() defined?",
        "What calls weight() on TreeBranch or TreeLeaf?",
        "Which methods return weight() on TreeBranch and TreeLeaf?",
        "What tests cover weight() for TreeBranch and TreeLeaf?",
        "Show me TreeBranch and TreeLeaf with weight().",
        "What does unrelated.weight() return given TreeBranch and TreeLeaf?",
        "What does TreeBranch.weight() return when I use TreeLeaf?",
        'What happens on TreeBranch and TreeLeaf with the string "weight()"?',
        "What happens on TreeBranch and TreeLeaf when I also call Tree() and weight()?",
        "What happens after TreeBranch.measure() and TreeLeaf.weight()?",
        "I call weight() on TreeBranch and TreeLeaf. What does root.report() return?",
        "I call weight() on TreeBranch and TreeLeaf. What does new TreeBranch() do?",
        "I call weight() on TreeBranch and TreeLeaf. What does new TreeBranch<Node>() do?",
        "I call weight() on TreeBranch and TreeLeaf. What does new TreeBranch<>() do?",
        "I call measure() then weight() on TreeBranch. What does the constructor initialize?",
        "I call weight() on TreeBranch and TreeLeaf. What does TreeBranch.measure return?",
        "What does other.TreeBranch.weight() return compared with other.TreeLeaf.weight()?",
        "Is weight() the same in TreeBranch.java and TreeLeaf?",
    ],
)
async def test_only_calls_about_the_named_types_can_change_a_page(question: str) -> None:
    st = _state(1, 2)
    rows = _rows()
    assert await place_related(st, rows, question, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "changes",
    [
        {"end_line": 709},
        {"elided": True},
        {"body": "public int weight() {"},
        {"body": "public int mass() { return 0; }"},
        {"via": "vector"},
        {"path": "other/TreeLeaf.java"},
        {"namespace": "other"},
        {"unit_id": "1"},
    ],
)
async def test_incomplete_or_conflicting_source_keeps_its_place(changes: dict[str, Any]) -> None:
    rows = _rows()
    rows[6] = rows[6].model_copy(update=changes)
    assert await place_related(_state(1, 2), rows, _QUERY, []) is rows


@pytest.mark.parametrize(
    "case",
    [
        "duplicate",
        "overload",
        "ambiguous_type",
        "reranked",
        "ambiguous_symbol",
        "later_definition",
        "missing_definition",
        "repeated_definition",
        "constrained",
        "symbol",
        "partial",
    ],
)
async def test_ambiguous_or_specialized_searches_preserve_the_order(case: str) -> None:
    st = _state(1, 2)
    rows = _rows()
    duplicates: list[CodeUnit] = []
    target = rows[6]
    if case == "duplicate":
        duplicates.append(target.model_copy(update={"unit_id": "9"}))
    elif case == "overload":
        rows.insert(
            5,
            target.model_copy(
                update={"unit_id": "9", "symbol": target.symbol + "#2", "via": "vector"}
            ),
        )
    elif case == "ambiguous_type":
        duplicates.append(_unit(9, "TreeLeaf").model_copy(update={"path": "other/TreeLeaf.java"}))
    elif case == "reranked":
        st.reranked = frozenset({"1"})
    elif case == "ambiguous_symbol":
        st.definition_rows[0]["symbol_ids"] = ["x", "y"]
    elif case == "later_definition":
        st = _state(1, 4)
    elif case == "missing_definition":
        st = _state(20)
    elif case == "repeated_definition":
        st = _state(1, 1)
    elif case == "constrained":
        st.constrained = True
    elif case == "symbol":
        st.result.route = "symbol"
    else:
        st.result.legs_timed_out = ["vector"]
    assert await place_related(st, rows, _QUERY, duplicates) is rows
    assert not st.body_group

"""Keep a pair of observed operations together on one declared receiver."""

from __future__ import annotations

import pytest

from server.code.app.search.related_methods import place_java_context
from server.code.app.search.serve import _serve_page
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens
from server.settings import settings
from tests.unit.test_code_java_context import _function
from tests.unit.test_code_java_members import _REPO, _state, _unit
from tests.unit.test_code_related_methods import _order

_QUESTION = (
    'Given CacheTree rows = doc.children("valid"), what does rows.read("total") return? '
    'What list does rows.values("total") return?'
)


def _page() -> list[CodeUnit]:
    units = [
        _function(
            1,
            "values",
            "public List<String> values(String key) { List<String> out = new ArrayList<>(); "
            "for (Record row : entries) { if (row.contains(key)) out.add(row.get(key)); } "
            "return out; }",
        ),
        _unit(2, "Parser"),
        _unit(3, "CacheTree"),
        _unit(4, "Storage"),
        _unit(5, "Branch"),
        _unit(6, "Details"),
        _function(
            7,
            "read",
            "public String read(String key) { for (Record row : entries) { "
            "if (row.contains(key)) return row.get(key); } return null; }",
        ),
    ]
    units[-1].via = "vector"
    units[-1].lexical_rank = 0
    return units


@pytest.mark.parametrize(
    "condition", ["MAX_ROWS < 5", "LIMIT <= 3", "MIN < MAX", "LIMIT < 1 and ROWS > 0"]
)
async def test_a_comparison_is_not_a_generic_declaration(condition: str) -> None:
    units, st = _page(), _state(3)
    order = await _order(st, units, _QUESTION[:-1] + f" when {condition}?")
    assert [u.unit_id for u in order[:3]] == ["1", "7", "3"]
    assert st.body_group == ("1", "7")


@pytest.mark.parametrize("decay", [0.0, 0.3])
async def test_named_methods_keep_their_own_bodies_and_every_reserved_position(
    monkeypatch: pytest.MonkeyPatch, decay: float
) -> None:
    monkeypatch.setattr(settings, "code_search_file_saturation", decay)
    units, st = _page(), _state(3)
    original = [u.model_copy() for u in units]
    order = await _order(st, units, _QUESTION)
    assert [u.unit_id for u in order[:3]] == ["1", "7", "3"]
    assert [u.score for u in order] == [u.score for u in units]
    assert order[1].vector_rank == 7 and not order[1].lexical_rank
    assert sorted(u.unit_id for u in order) == sorted(u.unit_id for u in units)
    assert st.body_group == ("1", "7") and st.result.pool == order
    assert await _order(_state(3), units, _QUESTION.replace(" ", "\n"), k=2) == order
    assert await _order(_state(3), units, _QUESTION, k=7) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [*order[:2], *cards[2:]]))
    await _serve_page(
        _REPO,
        "o",
        "ns",
        st,
        order,
        top_k=5,
        token_budget=cap,
        bodies="auto",
        track_path="",
        embedder=None,
        question=_QUESTION,
    )
    assert st.result.tokens_returned == cap
    assert st.result.units == [*order[:2], *cards[2:]]
    assert units == original


def test_a_different_arity_can_share_the_name_but_not_receive_the_calls() -> None:
    rows, st = _page(), _state()
    other = _function(9, "read", "public String read(String key, String field) { return field; }")
    order = place_java_context(st, rows, _QUESTION, [other])
    assert order[1].unit_id == "7"
    assert st.body_group == ("1", "7")


@pytest.mark.parametrize("args", ["<String>", "<String, Value>"])
async def test_a_parameterized_declaration_identifies_the_same_receiver(args: str) -> None:
    rows, st = _page(), _state(3)
    query = _QUESTION.replace("CacheTree rows", f"CacheTree{args} rows")
    order = await _order(st, rows, query)
    assert order[1].unit_id == "7"
    assert st.body_group == ("1", "7")


async def test_an_exact_parameter_does_not_lose_the_method_to_a_disjoint_type() -> None:
    from tests.unit.test_code_java_documentation import _MODE, _mode

    rows, st = _mode(), _state(1, 2)
    rows[0].body = "class TreeWalker {\n    void walk(Traversal mode) {\n}\n"
    query = _MODE.replace("Which nodes", "I call walk(true). Which nodes")
    order = await _order(st, rows, query)
    assert [u.unit_id for u in order[:5]] == list("12675")
    assert st.body_group == ("6", "7", "5")


@pytest.mark.parametrize("location", ["outline", "duplicate"])
def test_a_reference_overload_can_receive_the_string_literal(location: str) -> None:
    rows, st = _page(), _state()
    rows[-1].body = rows[-1].body.replace("String key", "Object key")
    signature = "public String read(java.io.Serializable key)"
    other = _function(9, "read", signature + " { return key.toString(); }")
    if location == "outline":
        rows[2].body = "class CacheTree {\n    " + signature + " {\n}\n"
    hidden = [other] if location == "duplicate" else []
    assert place_java_context(st, rows, _QUESTION, hidden) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "query",
    [
        _QUESTION.replace("CacheTree rows", "Other rows"),
        _QUESTION.replace("CacheTree rows", "var rows"),
        _QUESTION.replace("CacheTree rows", "pkg.CacheTree rows"),
        _QUESTION.replace("rows.read", "other.read"),
        _QUESTION.replace("rows.read", "other.rows.read"),
        _QUESTION.replace("rows.read", "this.\n    rows.read"),
        _QUESTION.replace("rows.read", "other. rows.read"),
        _QUESTION.replace("CacheTree rows", "pkg.\n    CacheTree rows"),
        _QUESTION.replace('rows.read("total")', "rows.read(3)"),
        _QUESTION.replace('rows.read("total")', "rows.read(input)"),
        _QUESTION.replace("rows.values", "rows.read"),
        _QUESTION.replace("doc.children", "new Other"),
        "I set rows = replacement. " + _QUESTION,
        _QUESTION + " What does rows.size() return?",
        _QUESTION + " Which method calls rows.read()?",
        _QUESTION + " Where is it defined?",
        _QUESTION + " Show its tests.",
    ],
)
def test_the_pair_requires_a_unique_receiver_and_both_calls(query: str) -> None:
    rows, st = _page(), _state()
    assert place_java_context(st, rows, query, []) is rows
    assert not st.body_group


@pytest.mark.parametrize(
    "case", ["overload", "shadow", "missing", "partial", "scope", "reserved", "different", "hidden"]
)
def test_a_partial_or_ambiguous_candidate_cannot_displace_a_hit(case: str) -> None:
    rows, st = _page(), _state()
    hidden = []
    if case == "overload":
        hidden.append(_function(9, "read", "public String read(Object key) { return name; }"))
    elif case == "shadow":
        hidden.append(rows[0].model_copy(update={"path": "other/CacheTree.java"}))
    elif case == "missing":
        rows[-1].elided = True
    elif case == "partial":
        st.result.legs_timed_out = ["vector"]
    elif case == "scope":
        st.constrained = True
    elif case == "reserved":
        st = _state(2, 3, 4, 5)
    elif case == "different":
        rows[-1].path = "pkg/Tree.java"
    else:
        hidden.append(rows[-1].model_copy(update={"namespace": "other"}))
    assert place_java_context(st, rows, _QUESTION, hidden) is rows
    assert not st.body_group

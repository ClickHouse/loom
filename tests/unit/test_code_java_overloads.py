"""Literal arguments can identify a Java overload and the implementation it calls."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.search.java_overloads import prefer_literal_overload
from server.code.app.search.related_methods import place_java_context
from server.code.app.search.state import _POOL_KEEP
from server.code.app.search_fanout import FANOUT_MEMBER
from server.code.domain.extract.chunker import _ELIDE_DEFAULT, continuation_prefix
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens, unit_from_chunk
from tests.unit.test_code_java_documentation import _serve
from tests.unit.test_code_java_members import _state, _unit
from tests.unit.test_code_related_methods import _order
from tests.unit.test_code_search_definition_leg import _Repo, _search, _sym

_PATH = "pkg/Palette.java"
_SCOPE = "pkg.Palette::Palette.lookup"


def _row(i: int, param: str) -> dict[str, Any]:
    return {
        "chunk_id": f"method-{i}",
        "path": _PATH,
        "scope": _SCOPE,
        "kind": "function",
        "start_line": 20 * i,
        "end_line": 20 * i + 2,
        "symbol_ids": [f"symbol-{i}"],
        "content": f"public String lookup(final {param} v) {{\n    return map.get(v);\n}}\n",
        "context_description": "",
    }


class _Overloads(_Repo):
    def __init__(self, first: str, second: str) -> None:
        super().__init__()
        self.first = _row(1, first)
        self.second = _row(2, second)

    async def symbols_named(
        self, org: str, ns: str, names: list[str], *, qualified: list[str], per_name: int
    ) -> list[dict[str, Any]]:
        self.calls.append("symbols_named")
        return [_sym("lookup", _SCOPE, _PATH) for _ in range(2)] if "lookup" in names else []

    async def definition_chunks(
        self, org: str, ns: str, model: str, definitions: list[tuple[str, str]], **k: Any
    ) -> list[dict[str, Any]]:
        self.calls.append("definition_chunks")
        return [self.first] if (_PATH, _SCOPE) in definitions else []

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        rows = await super().vector_search_chunks(*a, **k)
        return [*rows, dict(self.first, distance=0.25), dict(self.second, distance=0.3)]


@pytest.mark.parametrize(
    "arg,first,exact",
    [
        ('"navy"', "char", "String"),
        ('"a,b"', "int", "java.lang.String"),
        ("true", "String", "boolean"),
        ("15", "String", "int"),
        ("'X'", "String", "char"),
    ],
)
@pytest.mark.parametrize("bodies", ["auto", "none"])
def test_a_literal_can_select_the_other_definition(
    arg: str, first: str, exact: str, bodies: str
) -> None:
    repo = _Overloads(first, exact)
    question = f"In Palette what does lookup({arg}) return?"
    result = _search(repo, question, top_k=3, bodies=bodies)
    assert [u.unit_id for u in result.units] == ["a", "method-2", "c"]
    assert repo.calls == ["symbols_named", "definition_chunks"]
    assert result.units[1].start_line == 40
    assert result.units[1].score == result.units[0].score
    assert result.units[1].vector_rank == 4
    assert result.units[1].via == "vector"
    if bodies == "auto":
        assert result.units[1].body == repo.second["content"]
    else:
        assert result.units[1].elided


def test_the_first_page_and_deeper_page_agree() -> None:
    question = 'In Palette what does lookup("gold") return?'
    for limit in (2, 3, 4, 5):
        repo = _Overloads("char", "String")
        result = _search(repo, question, top_k=limit)
        assert [u.unit_id for u in result.units] == ["a", "method-2", "c", "b", "method-1"][:limit]
        assert repo.calls == ["symbols_named", "definition_chunks"]


@pytest.mark.parametrize(
    "expression",
    [
        "lookup(value)",
        "lookup(null)",
        "lookup(flag ? 1 : 2)",
        "lookup('two')",
        'lookup("a", "b")',
        'lookup("first") and lookup(42)',
        'lookup("text") and other.lookup(1)',
        "example('lookup(\"x\")')",
        'other.lookup("key")',
        'other. lookup("key")',
        'lookup("a" + suffix)',
    ],
)
def test_an_ambiguous_query_keeps_the_original_choice(expression: str) -> None:
    st = _state(2)
    st.definition_rows = [first := _row(1, "int")]
    extra = _row(2, "String")
    question = f"What does {expression} return?"
    prefer_literal_overload(st, [(first, 1.0), (extra, 0.9)], question)
    assert st.definition_rows == [first]


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "scope",
        "other",
        "overlap",
        "symbol",
        "symbol-only",
        "ambiguous",
        "stale",
        "truncated",
        "static",
        "duplicate",
        "held",
        "limited",
        "partial",
        "history",
        "abstain",
        "fanout",
        "multiple",
    ],
)
def test_the_new_choice_requires_two_distinct_matching_rows(case: str) -> None:
    st = _state(2)
    first, extra = _row(1, "char"), _row(2, "String")
    st.definition_rows = [first]
    rows = [first.copy(), extra]
    if case == "missing":
        extra["symbol_ids"] = []
    elif case == "scope":
        extra["scope"] += "Other"
    elif case == "other":
        extra["path"] = "other/Palette.java"
    elif case == "overlap":
        extra.update(start_line=21, end_line=23)
    elif case == "symbol":
        extra["symbol_ids"] = first["symbol_ids"]
    elif case == "symbol-only":
        st.shape = "symbol"
    elif case == "ambiguous":
        extra["symbol_ids"].append("second")
    elif case == "stale":
        rows[0]["start_line"] += 1
    elif case == "truncated":
        extra["content"] = extra["content"].split("}")[0]
    elif case == "static":
        extra["content"] = extra["content"].replace("public", "public static")
    elif case == "duplicate":
        rows.append(_row(3, "String"))
    elif case == "held":
        rows[0] = _row(3, "int")
    elif case == "limited":
        st.constrained = True
    elif case == "partial":
        st.result.legs_timed_out.append("vector")
    elif case == "history":
        st.history_rows = [first]
    elif case == "abstain":
        st.result.abstain = True
    elif case == "multiple":
        st.definition_rows.append(dict(first, path="another/Palette.java"))
        st.work["named_definitions"] = 2
    before = st.definition_rows.copy()
    token = FANOUT_MEMBER.set(case == "fanout")
    try:
        prefer_literal_overload(
            st, [(r, 1.0) for r in rows], 'In Palette what does lookup("name") return?'
        )
        assert st.definition_rows == before
    finally:
        FANOUT_MEMBER.reset(token)


_CALL = 'Labels.shorten("A,🌿 garden", 5, "...", true)'
_QUESTION = f"What exact string comes back from `{_CALL}`? What if the last argument is false?"
_PARAMS = "final String label, int width, final String suffix, final boolean words"
_FORWARD = 'return shorten(label, width, suffix, words, " ");'


def _static(i: int, params: str, body: str) -> dict[str, Any]:
    code = f"public static String shorten({params}) {{\n    {body}\n}}\n"
    return {
        "chunk_id": str(i),
        "path": "pkg/Labels.java",
        "scope": "pkg.Labels::Labels.shorten",
        "kind": "function",
        "start_line": 100 * i,
        "end_line": 100 * i + code.count("\n") - 1,
        "symbol_ids": [f"symbol-{i}"],
        "content": code,
    }


def _overloads() -> list[dict[str, Any]]:
    return [
        _static(1, "String label, int width", 'return shorten(label, width, "...", false);'),
        _static(2, _PARAMS, _FORWARD),
        _static(
            6,
            _PARAMS + ", String separator",
            "if (label.length() <= width) return label;\n"
            "    int end = words ? label.lastIndexOf(separator, width) : width;\n"
            "    return label.substring(0, end < 0 ? width : end) + suffix;",
        ),
    ]


def test_the_qualified_call_selects_the_exact_static_overload() -> None:
    first, direct, target = _overloads()
    st = _state(2)
    st.definition_rows = [first.copy()]
    prefer_literal_overload(st, [(first, 1.0), (target, 0.9), (direct, 0.8)], _QUESTION)
    assert st.definition_rows == [direct]


@pytest.mark.parametrize(
    "call",
    [
        _CALL.replace("Labels", "Other"),
        _CALL.replace("Labels", "labels"),
        _CALL.replace("5", "5 + 1"),
        _CALL.replace("5", "width++"),
        _CALL.replace("5", '"5"'),
        _CALL.replace('"..."', "null"),
        _CALL.replace("true", "enabled"),
        _CALL + " and " + _CALL.replace("true", "false"),
    ],
)
def test_a_qualified_call_requires_one_owner_and_exact_literal_types(call: str) -> None:
    first, direct, target = _overloads()
    st = _state(2)
    st.definition_rows = [first]
    prefer_literal_overload(
        st, [(first, 1.0), (direct, 0.9), (target, 0.8)], f"What does {call} return?"
    )
    assert st.definition_rows == [first]


@pytest.mark.parametrize("case", ["instance", "duplicate", "widening", "other_path"])
def test_only_a_unique_static_definition_in_the_same_scope_can_replace_the_pin(case: str) -> None:
    first, direct, target = _overloads()
    st = _state(2)
    st.definition_rows = [first]
    rows = [first, direct, target]
    if case == "instance":
        direct["content"] = direct["content"].replace("static ", "")
    elif case == "duplicate":
        rows.append(_static(7, _PARAMS, "return label;"))
    elif case == "widening":
        direct["content"] = direct["content"].replace("int width", "long width")
    else:
        direct["path"] = "other/Labels.java"
    prefer_literal_overload(st, [(row, 1.0) for row in rows], _QUESTION)
    assert st.definition_rows == [first]


def _ranked() -> list[CodeUnit]:
    _, direct, target = _overloads()
    owner = _unit(1, "Labels")
    owner.end_line = 250
    owner.body = (
        continuation_prefix("//")
        + "public "
        + owner.body.removesuffix("}\n")
        + direct["content"].partition("\n")[0]
        + "\n"
        + _ELIDE_DEFAULT
    )
    tail = _unit(7, "Labels")
    tail.start_line, tail.end_line = 251, 620
    tail.body = (
        continuation_prefix("//")
        + "public class Labels {\n"
        + target["content"].partition("\n")[0]
        + "\n"
        + _ELIDE_DEFAULT
        + "}\n"
    )
    return [
        owner,
        unit_from_chunk(direct, score=0.5).model_copy(update={"via": "both", "vector_rank": 2}),
        *(_unit(i, f"Type{i}") for i in range(3, 6)),
        unit_from_chunk(target, score=1 / 6).model_copy(update={"via": "both", "vector_rank": 3}),
        tail,
        *(_unit(i, f"Type{i}") for i in range(8, _POOL_KEEP + 8)),
    ]


async def test_the_static_call_and_its_implementation_get_body_space_before_the_outline() -> None:
    rows, st = _ranked(), _state(2)
    order = await _order(st, rows, _QUESTION)
    assert order[:2] == rows[:2]
    assert order[2] == rows[5].model_copy(update={"score": rows[2].score})
    assert st.body_group == ("2", "6")
    assert st.result.pool == order[:_POOL_KEEP]
    assert await _order(_state(2), rows, _QUESTION, k=2) == order
    cards, _ = budget_units(order[:5], 0, bodies="none")
    cap = sum(map(estimate_unit_tokens, [order[0], *cards[1:]]))
    ordinary, _ = budget_units(order[:5], cap)
    assert ordinary[0].body and ordinary[2].elided
    await _serve(st, order, _QUESTION, cap)
    assert st.result.tokens_returned <= cap
    assert len(st.result.units) == 5
    assert st.result.units[1:3] == order[1:3]
    await _serve(st, order, _QUESTION, cap, bodies="none")
    assert st.result.units == cards


@pytest.mark.parametrize(
    "question",
    [
        "What's the result of Labels.shorten(\"A garden\", 5) if I don't pass the suffix? "
        f"What does {_CALL} return?",
        f"What does other. /* comment */ {_CALL} return?",
        f"I set Labels = another. What does {_CALL} return?",
        f"Given Other<String> Labels; what does {_CALL} return?",
        f"We use {_CALL} on users' names, and Labels.shorten(\"A\", 5) on groups' names. "
        "What does the second call return?",
        f"We use {_CALL} on users' names, and shorten(\"A\", 5) on groups' names. "
        "What does the second call return?",
    ],
)
async def test_a_hidden_qualifier_or_second_call_keeps_both_decisions(question: str) -> None:
    first, direct, target = _overloads()
    st = _state(2)
    st.definition_rows = [first]
    prefer_literal_overload(st, [(first, 1.0), (direct, 0.9), (target, 0.8)], question)
    assert st.definition_rows == [first]
    rows, st = _ranked(), _state(2)
    await _order(st, rows, question)
    assert not st.body_group


async def test_a_new_outline_part_can_start_on_the_delegated_method() -> None:
    rows, st = _ranked(), _state(2)
    rows[0].end_line = rows[5].start_line - 1
    rows[6].start_line = rows[5].start_line
    await _order(st, rows, _QUESTION)
    assert st.body_group == ("2", "6")


@pytest.mark.parametrize(
    "issue",
    [
        "receiver",
        "expression",
        "reordered",
        "mutation",
        "parameter",
        "instance",
        "duplicate",
        "refill",
    ],
)
def test_an_unverified_handoff_keeps_the_original_order(issue: str) -> None:
    rows, st = _ranked(), _state(2)
    tail, target = rows.pop(6), rows.pop(5)
    duplicates = [tail, target]
    if issue == "receiver":
        rows[1].body = rows[1].body.replace("return shorten", "return other.shorten")
    elif issue == "expression":
        rows[1].body = rows[1].body.replace("label, width,", "label, width + 1,")
    elif issue == "reordered":
        rows[1].body = rows[1].body.replace("label, width, suffix", "suffix, width, label")
    elif issue == "mutation":
        rows[1].body = rows[1].body.replace(_FORWARD, "width++; " + _FORWARD)
    elif issue == "parameter":
        target.body = target.body.replace("String separator", "char separator")
    elif issue == "instance":
        target.body = target.body.replace("static ", "")
    elif issue == "duplicate":
        duplicates.append(target.model_copy(update={"unit_id": "another"}))
    else:
        rows = rows[: _POOL_KEEP - 1]
    assert place_java_context(st, rows, _QUESTION, duplicates) is rows
    assert not st.body_group

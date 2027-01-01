"""A single literal argument can identify a different method in the same file."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.search.java_overloads import prefer_literal_overload
from server.code.app.search_fanout import FANOUT_MEMBER
from tests.unit.test_code_java_members import _state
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

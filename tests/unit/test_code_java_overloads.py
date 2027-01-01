"""A single literal argument can identify a different method in the same file."""

from __future__ import annotations

from typing import Any

import pytest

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

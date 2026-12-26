"""The fuzzy symbol leg gates with `lower(name) LIKE` so the
n-gram index on lower(name) prunes granules; the
`positionCaseInsensitive` predicate keeps the exact semantics."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.search.symbol import _fuzzy_symbol_vote
from server.code.store.index import CodeRepo, like_contains
from tests.unit.ch_fake import RecordingCH


def test_like_contains_escapes_every_wildcard_so_the_gate_is_a_substring_test() -> None:
    assert like_contains("quo") == "%quo%"
    assert like_contains("50%_x\\y") == "%50\\%\\_x\\\\y%"
    assert like_contains("") == "%%"


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls.append((sql, params or {}))
        return []


def test_symbols_fuzzy_gates_with_lower_like_and_keeps_the_position_predicate() -> None:
    ch = _CH()
    repo = CodeRepo.__new__(CodeRepo)
    repo._ch = ch  # type: ignore[attr-defined]
    asyncio.run(repo.symbols_fuzzy("o", "code-x", "Enforced", limit=1))
    sql, params = ch.calls[0]
    assert "AND lower(name) LIKE {like:String}" in sql
    assert "AND positionCaseInsensitive(name, {needle:String}) > 0" in sql
    assert params["like"] == "%enforced%" and params["needle"] == "Enforced"
    assert sql.index("LIKE {like:String}") < sql.index("positionCaseInsensitive")
    assert "SELECT *" in sql and "ORDER BY tier DESC" in sql


@pytest.mark.parametrize("found", [False, True])
async def test_fuzzy_vote_checks_for_a_live_match_without_ranking_symbols(found: bool) -> None:
    ch = RecordingCH().on("FROM loom.code_symbols", [{"hit": 1}] if found else [])
    work = {"symbol_queries": 0}
    hit = await _fuzzy_symbol_vote(CodeRepo(ch), "o", "code-x", "retry upload_Chunk", work)
    assert hit is found
    assert work == {"symbol_queries": 1}
    (call,) = ch.statements("FROM loom.code_symbols")
    sql = " ".join(call.sql.split())
    assert "SELECT 1 AS hit FROM loom.code_symbols FINAL" in sql
    assert "org = {org:String} AND namespace = {ns:String}" in sql
    assert "lower(name) LIKE {like:String}" in sql
    assert "positionCaseInsensitive(name, {needle:String}) > 0" in sql
    assert "tombstoned_at IS NULL" in sql and "ORDER BY" not in sql
    assert sql.endswith("LIMIT 1")
    assert call.params["org"] == "o" and call.params["ns"] == "code-x"
    assert call.params["needle"] == "upload_Chunk" and call.params["like"] == r"%upload\_chunk%"

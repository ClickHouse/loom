"""The lexical candidates of namespaces an audience cut are counted, not searched.

`lexical_candidate_counts` counts, per namespace, the chunks the lexical leg would
score above 0 for the same tokens, prefix and scope, at most `cap` each: it reads no
content, ranks nothing and binds parameters of its own.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from server.code.domain.search_scope import build_scope
from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl


class _Recorder:
    """Records each statement and its parameters; answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), settings))
        return self.rows


@pytest.mark.asyncio
async def test_one_statement_counts_every_namespace_and_reads_no_content() -> None:
    ch = _Recorder([{"namespace": "s", "n": 3}, {"namespace": "b", "n": 200}])
    found = await CodeRepo(ch).lexical_candidate_counts(  # type: ignore[arg-type]
        "acme",
        ["s", "b"],
        "m",
        ["quota", "parse"],
        path_prefix="src/",
        cap=200,
        settings={"max_execution_time": 0.5},
    )
    assert found == {"s": 3, "b": 200}
    assert len(ch.calls) == 1
    sql, params, settings = ch.calls[0]
    assert params == {
        "org": "acme",
        "wh_ns": ["s", "b"],
        "model": "m",
        "wh_tokens": ["quota", "parse"],
        "wh_cap": 200,
        "wh_gate": "quota parse",
        "wh_prefix": "src/",
    }
    assert settings == {"max_execution_time": 0.5}
    assert "content" not in sql and "ORDER BY" not in sql
    assert "LIMIT {wh_cap:UInt32} BY namespace" in sql
    assert "hasAnyTokens(lexemes, {wh_gate:String})" in sql


@pytest.mark.asyncio
async def test_an_underscore_only_token_drops_the_text_index_gate() -> None:
    ch = _Recorder([])
    await CodeRepo(ch).lexical_candidate_counts("acme", ["s"], "m", ["__"])  # type: ignore[arg-type]
    sql, params, _ = ch.calls[0]
    assert "hasAnyTokens" not in sql and "wh_gate" not in params


@pytest.mark.asyncio
async def test_no_token_or_no_namespace_reads_nothing() -> None:
    ch = _Recorder([])
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await repo.lexical_candidate_counts("acme", ["s"], "m", []) == {}
    assert await repo.lexical_candidate_counts("acme", [], "m", ["quota"]) == {}
    assert ch.calls == []


@pytest.mark.asyncio
async def test_the_scope_predicates_are_the_lexical_legs() -> None:
    scope = build_scope(path_globs=["src/**"])
    ch = _Recorder([])
    await CodeRepo(ch).lexical_candidate_counts(  # type: ignore[arg-type]
        "acme", ["s"], "m", ["quota"], scope=scope
    )
    sql, params, _ = ch.calls[0]
    scope_sql, scope_params = scope.where_sql()
    assert re.sub(r"\s+", " ", scope_sql).strip() in re.sub(r"\s+", " ", sql)
    assert scope_params.items() <= params.items()


def _row(path: str, lexemes: str, *, ns: str, org: str = "o", model: str = "m") -> str:
    cid = uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{ns}/{model}/{path}")
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        "content, lexemes, embedding) VALUES "
        f"('{org}', '{ns}', '{model}', '{path}', '{cid}', '', '{lexemes}', "
        "arrayResize([0.1], 3072, 0.1))"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_count_matches_the_lexical_legs_rows_and_stops_at_the_cap() -> None:
    rows = [
        _row("src/a.py", "quota store", ns="s"),
        _row("src/b.py", "parse quota_key", ns="s"),
        _row("lib/c.py", "quota", ns="s"),
        _row("src/d.py", "partial", ns="s"),
        *(_row(f"src/{i}.py", "quota", ns="b") for i in range(5)),
        _row("src/e.py", "quota", ns="s", model="other"),
        _row("src/f.py", "quota", ns="s", org="other"),
    ]
    repo = CodeRepo(  # type: ignore[arg-type]
        LocalCH("SET enable_quantized_codec = 1", ddl("code_chunks"), *rows)
    )
    tokens = ["quota", "parse"]
    found = await repo.lexical_candidate_counts(
        "o", ["s", "b"], "m", tokens, path_prefix="src/", cap=3
    )
    scored = await repo.lexical_search_chunks("o", "s", "m", tokens, [1.0, 1.0], path_prefix="src/")
    assert found["s"] == len(scored) == 2
    # five match in `b`; the count stops at the cap
    assert found["b"] == 3

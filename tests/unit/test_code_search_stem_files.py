"""File-name hints in prose search must preserve the ranked units and their provenance."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from server.code.app.search import search
from server.code.app.search.stem_files import question_keywords, stem_definitions
from server.code.domain import deadline
from server.settings import settings
from tests.unit.code_search_world import ChunkRepo, Embedder, chunk_row


def test_a_tour_and_a_test_question_name_no_file() -> None:
    assert question_keywords("how does zod parse a schema") == ["zod", "parse", "schema"]
    assert question_keywords("Give me a tour of this codebase") == []
    assert question_keywords("where are the tests for parse") == []
    assert question_keywords("safeParse") == []


CHUNK = UUID(int=17)


class _Source(ChunkRepo):
    def __init__(self, path: str = "src/parse.ts", *, present: bool = False) -> None:
        self.reads = 0
        self.path = path
        self.name = "Parse" if path.endswith(".java") else "_parse"
        self.unit = {
            **chunk_row(str(CHUNK), path, "lib::" + self.name, 12, lex_score=5, distance=0.5),
            "chunk_id": CHUNK,
            "symbol_ids": ["parser"],
        }
        if path.endswith(".java"):
            self.unit["kind"] = "class_skeleton"
        if present:
            self.rows = (*self.rows, self.unit)

    async def list_files(self, org: str, ns: str, *, glob_re: str, limit: int) -> Any:
        self.reads += 1
        paths = [self.path, "src/parseUtil.ts", "src/safeParse.ts"]
        return [{"path": p} for p in paths if re.search(glob_re, p)][:limit], len(paths)

    async def outline_rows_for_paths(self, org: str, ns: str, paths: list[str], **kw: Any) -> Any:
        self.reads += 1
        return {
            p: [
                {
                    "name": self.name,
                    "kind": "class" if p.endswith(".java") else "function",
                    "symbol_id": "parser",
                }
            ]
            for p in paths
        }, ""

    async def chunks_for_paths(
        self, org: str, ns: str, model: str, paths: list[str], **kw: Any
    ) -> Any:
        self.reads += 1
        return (
            [chunk_row("header", self.path, "header", 1), self.unit] if self.path in paths else []
        )

    async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, Any]:
        return {"parser": {"fan_in_nontest": 17}} if "parser" in ids else {}


async def _results(repo: _Source, **kw: Any) -> Any:
    return await search(
        repo,
        "acme",
        "code-parse",
        query="how does zod parse a schema",
        embedding_model="m",
        embedder=Embedder(),
        rerank_endpoint="none",
        **kw,
    )


@pytest.mark.parametrize("top_k", [1, 5])
@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("path", ["src/parse.ts", "src/Parse.java"])
async def test_one_defining_chunk_keeps_its_fan_in_and_retrieval_legs(
    monkeypatch: pytest.MonkeyPatch, path: str, top_k: int, present: bool
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repo = _Source(path, present=present)
    result = await _results(repo, top_k=top_k)
    assert repo.reads == 3
    assert [u.unit_id for u in result.pool].count(str(CHUNK)) == 1
    lead = result.units[0]
    assert (lead.unit_id, lead.path, lead.fan_in) == (str(CHUNK), path, 17)
    if present:
        assert lead.via == "both" and lead.lexical_rank and lead.vector_rank
    else:
        assert (lead.via, lead.lexical_rank, lead.vector_rank) == ("definition", 0, 0)
        assert lead.model_dump()["via"] == "definition"


@pytest.mark.parametrize(
    "path",
    [
        "tests/parse.ts",
        "e2e/parse.ts",
        "e2e/parse.py",
        "src/integration-tests/parse.ts",
        "Tests/Parse.java",
        "spec/parse.rb",
        "cypress/parse.ts",
        "Tests/ParserTests/Parse.swift",
        "fixtures/parse.ts",
        "testdata/parse.go",
        "generated/parse.ts",
        "docs/parse.ts",
        "Docs/Parse.java",
        "Documentation/Parse.java",
        "Generated/Parse.java",
        "Fixtures/Parse.java",
        "CI/Parse.java",
        "TestData/Parse.java",
        ".github/actions/parse.ts",
    ],
)
async def test_only_source_files_reach_the_outline_lookup(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repo = _Source(path)
    result = await _results(repo)
    assert result.units
    assert all(u.path != path for u in result.units)
    assert repo.reads == 1


@pytest.mark.parametrize("fault", ["suffix", "no id", "unrelated chunk", "missing symbol"])
async def test_a_filename_alone_cannot_promote_a_chunk(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repo = _Source()
    if fault == "suffix":
        repo.name = "safeParse"
    if fault == "missing symbol":
        repo.name = "other"
    if fault == "no id":
        repo.unit["symbol_ids"] = []
    if fault == "unrelated chunk":
        repo.unit["scope"] = "lib::unrelated"
    result = await _results(repo)
    assert result.units
    assert all(u.path != repo.path for u in result.units)


@pytest.mark.parametrize(
    "options",
    [
        {"path_prefix": "src/"},
        {"legs": "vector"},
        {"sort_by": "fan_in"},
        {"min_fan_in": 1},
        {"exclude_unit_ids": [str(CHUNK)]},
    ],
)
async def test_filtered_search_does_not_fetch_file_hints(
    monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repo = _Source()
    await _results(repo, **options)
    assert repo.reads == 0


@pytest.mark.parametrize("ms", [1, 100])
async def test_file_hint_obeys_the_search_deadline(ms: int) -> None:
    class Slow(_Source):
        async def list_files(self, *a: Any, **kw: Any) -> Any:
            self.reads += 1
            await asyncio.Future()

    repo = Slow()
    st = SimpleNamespace(
        result=SimpleNamespace(abstain=False, partial=False, budget=deadline.Budget(ms=ms)),
        model="m",
        definition_rows=[],
        history_units=[],
        history_section={},
    )
    async with asyncio.timeout(2):
        assert (
            await stem_definitions(cast(Any, repo), "o", "n", cast(Any, st), "how does parse work")
            == {}
        )
    assert repo.reads == int(ms == 100)
    assert st.definitions_cut


async def test_package_lookup_keeps_the_file_lookup_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)

    async def stalled(*a: Any, **kw: Any) -> Any:
        await asyncio.Future()

    repo = _Source(present=True)
    monkeypatch.setattr(repo, "list_files", stalled)
    async with asyncio.timeout(3):
        result = await _results(repo, deadline_ms=300)
    assert result.units
    assert "file definitions cut at the deadline" in result.partial_reason
    assert "package entries skipped" in result.partial_reason


@pytest.mark.parametrize("present", [True, False])
async def test_matching_class_respects_functions_first(
    monkeypatch: pytest.MonkeyPatch, present: bool
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 4)
    repo = _Source("src/Parse.java", present=present)
    result = await _results(repo, kind_prior="functions_first")
    assert repo.reads == 0
    assert any(unit.path == repo.path for unit in result.units) == present
    if present:
        assert "kind_prior=functions_first:moved" in result.score_explanation
    assert result.units[0].kind == "function"


async def test_definition_gets_caller_stats_even_with_a_full_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_fusion_signals", True)
    repo = _Source()
    repo.rows = tuple(
        {
            **chunk_row(str(i), f"src/c{i}.java", f"app::C{i}", 1, lex_score=10, distance=0.1),
            "kind": "class_skeleton",
            "symbol_ids": [f"c{i}-{j}" for j in range(10)],
        }
        for i in range(100)
    )
    result = await _results(repo)
    assert (result.units[0].path, result.units[0].fan_in) == (repo.path, 17)

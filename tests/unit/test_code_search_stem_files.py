"""A prose question leads with the source file its word names."""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from server.code.app.search.stem_files import (
    chunk_for_keyword,
    files_defining,
    lead_stem_files,
    question_keywords,
)
from server.code.domain.units import CodeUnit


def test_a_tour_and_a_test_question_name_no_file() -> None:
    assert question_keywords("how does zod parse a schema") == ["zod", "parse", "schema"]
    assert question_keywords("Give me a tour of this codebase") == []
    assert question_keywords("where are the tests for parse") == []
    assert question_keywords("safeParse") == []


def test_a_class_defines_the_word_and_a_generated_file_does_not() -> None:
    listed = ["src/Parse.java", "generated/parse.ts"]
    symbols = [
        {"path": listed[0], "name": "Parse", "kind": "class"},
        {"path": listed[1], "name": "parse", "kind": "function"},
    ]
    assert files_defining("parse", listed, symbols) == ["src/Parse.java"]
    skeleton = [{"path": "src/parse.ts", "name": "parse", "kind": "class_skeleton"}]
    assert files_defining("parse", ["src/parse.ts"], skeleton) == []


def test_a_stem_listing_matches_ignoring_case() -> None:
    from server.code.store.index.files import FilesMixin

    source = inspect.getsource(FilesMixin.list_files)
    assert "lowerUTF8" in source


def test_a_pascal_case_file_is_looked_up_by_its_own_stem() -> None:
    class _Repo:
        def __init__(self) -> None:
            self.names: list[str] = []

        async def list_files(self, org: str, ns: str, *, stem: str, limit: int) -> Any:
            return [{"path": "src/Parse.java"}], 1

        async def symbols_by_name(
            self, org: str, ns: str, name: str, *, path: str, limit: int
        ) -> Any:
            self.names.append(name)
            if name == "Parse":
                return [{"path": path, "name": "Parse", "kind": "class"}]
            return []

        async def chunks_for_paths(
            self, org: str, ns: str, model: str, paths: list[str], *, per_path: int
        ) -> Any:
            return [
                {
                    "chunk_id": "c1",
                    "path": paths[0],
                    "scope": "Parse",
                    "kind": "class_skeleton",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "class Parse {}",
                    "symbol_ids": ["s1"],
                    "context_description": "",
                }
            ]

    other = CodeUnit(
        unit_id="c0",
        path="src/Other.java",
        start_line=1,
        end_line=2,
        symbol="check",
        kind="function",
        body="",
        description="",
        score=0.2,
    )
    repo = _Repo()

    async def go() -> list[CodeUnit]:
        return await lead_stem_files(repo, "o", "n", "m", "how does it parse a schema", [other])

    out = asyncio.run(go())
    assert repo.names == ["Parse"]
    assert out[0].path == "src/Parse.java"


def test_only_a_file_that_defines_the_word_leads() -> None:
    listed = [
        "packages/zod/src/v4/core/parse.ts",
        "packages/zod/src/v4/classic/parse.ts",
        "packages/zod/src/v4/classic/tests/parse.test.ts",
        "packages/zod/src/v4/core/parseUtil.ts",
    ]
    symbols = [
        {"path": listed[0], "name": "_parse", "kind": "function"},
        {"path": listed[1], "name": "parse", "kind": "const"},
        {"path": listed[2], "name": "parse", "kind": "function"},
        {"path": listed[3], "name": "parseUtil", "kind": "function"},
    ]
    assert files_defining("parse", listed, symbols) == [listed[0], listed[1]]


def test_the_defining_chunk_leads_over_a_skeleton() -> None:
    rows = [
        {"scope": "parse::ZodSafeParseResult", "kind": "class_skeleton", "start_line": 1},
        {"scope": "parse::_parse", "kind": "function", "start_line": 22},
        {"scope": "parse::safeParse", "kind": "class_skeleton", "start_line": 40},
    ]
    assert chunk_for_keyword("parse", rows)["scope"] == "parse::_parse"


def test_a_stem_file_missing_from_the_pool_is_prepended() -> None:
    class _Repo:
        def __init__(self) -> None:
            self.asked: list[str] = []

        async def list_files(self, org: str, ns: str, *, stem: str, limit: int) -> Any:
            self.asked.append(stem)
            if stem != "parse":
                return [], 0
            return [{"path": "src/parse.ts"}, {"path": "src/parseUtil.ts"}], 2

        async def symbols_by_name(
            self, org: str, ns: str, name: str, *, path: str, limit: int
        ) -> Any:
            if path == "src/parse.ts" and name == "parse":
                return [{"path": path, "name": "parse", "kind": "function"}]
            return []

        async def chunks_for_paths(
            self, org: str, ns: str, model: str, paths: list[str], *, per_path: int
        ) -> Any:
            return [
                {
                    "chunk_id": "c1",
                    "path": paths[0],
                    "scope": "parse",
                    "kind": "function",
                    "start_line": 1,
                    "end_line": 4,
                    "content": "export function parse() {}",
                    "symbol_ids": ["s1"],
                    "context_description": "",
                }
            ]

    other = CodeUnit(
        unit_id="c0",
        path="src/compile.ts",
        start_line=1,
        end_line=2,
        symbol="check",
        kind="function",
        body="",
        description="",
        score=0.2,
    )

    async def go() -> list[CodeUnit]:
        return await lead_stem_files(_Repo(), "o", "n", "m", "how does zod parse a schema", [other])

    out = asyncio.run(go())
    assert [unit.path for unit in out[:2]] == ["src/parse.ts", "src/compile.ts"]
    assert out[0].score > out[1].score

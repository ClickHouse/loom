"""The store read the publish fence makes over retired definitions: the paths asked about,
under the served embedding model, and the file row that says the path had chunks to retire.
`code.branch.diff` asks it of the paths it took definitions from, after the read; nothing
here reads outside those paths or the chunk rows they hold.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.store.index import CodeRepo


class _CH:
    """A client that answers the two statements by path and records them as sent."""

    def __init__(self, chunk_paths: list[str], file_paths: list[str]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.chunk_paths = chunk_paths
        self.file_paths = file_paths

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((" ".join(sql.split()), params))
        if "loom.code_files" in sql:
            return [{"path": p} for p in self.file_paths if p in params["paths"]]
        return [{"path": p, "live": 0, "gone": 1} for p in self.chunk_paths if p in params["paths"]]


def test_a_live_file_row_over_retired_chunks_is_the_path_the_read_names() -> None:
    ch = _CH(chunk_paths=["a.py", "b.py"], file_paths=["a.py"])
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    got = asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["a.py", "b.py"], "m"))
    # b.py's chunks are retired but no live file row declares chunks there: no file row to
    # be mid-publish over, so it is not the answer
    assert got == {"a.py"}
    (chunks_sql, chunks_params), (files_sql, files_params) = ch.calls
    assert "FROM loom.code_chunks FINAL" in chunks_sql
    assert "embedding_model = {model:String}" in chunks_sql
    assert "path IN {paths:Array(String)}" in chunks_sql
    assert "content_hash != ''" in chunks_sql and "notEmpty(symbol_ids)" in chunks_sql
    assert "HAVING gone > 0 AND live = 0" in chunks_sql
    assert chunks_params == {
        "org": "acme",
        "ns": "code-x",
        "model": "m",
        "paths": ["a.py", "b.py"],
    }
    assert "FROM loom.code_files FINAL" in files_sql
    assert "tombstoned_at IS NULL AND chunk_count > 0" in files_sql
    # the second read asks about the paths the first one left with no live definition chunk
    assert files_params == {"org": "acme", "ns": "code-x", "paths": ["a.py", "b.py"]}


def test_a_settled_namespace_runs_the_file_row_read_no_time() -> None:
    ch = _CH(chunk_paths=[], file_paths=[])
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    assert (
        asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["a.py"], "m")) == set()
    )
    assert len(ch.calls) == 1


def test_the_chunk_read_is_bounded_by_five_hundred_paths_a_statement() -> None:
    ch = _CH(chunk_paths=[], file_paths=[])
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    paths = [f"pkg/p{i}.py" for i in range(1200)]
    asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", paths, "m"))
    assert [len(params["paths"]) for _, params in ch.calls] == [500, 500, 200]


def test_no_paths_asks_nothing() -> None:
    ch = _CH(chunk_paths=[], file_paths=[])
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    assert asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", [], "m")) == set()
    assert ch.calls == []

"""The store read the publish fence makes over retired definitions: the paths asked about,
under the served embedding model, and the file row that says the path declares definitions.
`code.branch.diff` asks it of the paths it took definitions from, after the read; nothing
here reads outside those paths or the chunk rows they hold.

The file row is the row a publication wrote, after the chunks and symbols it describes, so
it is what says whether the publication that retired a path's definitions has replaced the
path's row yet: a settled file that declares none reads `symbol_count` 0 and is left alone,
where `chunk_count` — every source chunk, header and constant included — cannot tell it from
a publish in progress.
"""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.store.index import CodeRepo


class _CH:
    """A client that answers the two statements from rows and records them as sent: the chunk
    rows, live and tombstoned, and the live file row a publication wrote. Each statement is
    applied with the predicate it carries, so a test can hold the rows of one state and see
    which state the read takes it for."""

    def __init__(
        self,
        chunks: list[dict[str, Any]] | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.chunks = chunks or []
        self.files = files or []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((" ".join(sql.split()), params))
        asked = set(params["paths"])
        if "loom.code_files" in sql:
            # the statement's own predicate: the file row that still declares definitions
            count = "symbol_count" if "symbol_count > 0" in sql else "chunk_count"
            return [
                {"path": r["path"]}
                for r in self.files
                if r["path"] in asked and r["tombstoned"] is False and r[count] > 0
            ]
        live: dict[str, int] = {}
        gone: dict[str, int] = {}
        for r in self.chunks:
            if r["path"] not in asked or not r["content_hash"] or not r["symbol_ids"]:
                continue  # the read's filter: a chunk row that carries a definition
            which = gone if r["tombstoned"] else live
            which[r["path"]] = which.get(r["path"], 0) + 1
        return [
            {"path": p, "live": 0, "gone": gone[p]}
            for p in sorted(gone)
            if gone[p] > 0 and live.get(p, 0) == 0
        ]


def _after_a_replacement(*, row_written: bool) -> tuple[list[dict], list[dict]]:
    """The rows `lib.py` leaves when a publication replaced its last function with an import
    block and a module constant: the function's chunk is a tombstone, the two source chunks
    the replacement text chunked into are live and carry no definition tag. `row_written` is
    the publication's own file row, written last, which declares no definition; False is the
    same publication caught between its chunk tombstones and that row, where the live file
    row is the one the previous publication left and that one declared the function."""
    chunks = [
        {"path": "lib.py", "content_hash": "a" * 64, "symbol_ids": ["s1"], "tombstoned": True},
        {"path": "lib.py", "content_hash": "b" * 64, "symbol_ids": [], "tombstoned": False},
        {"path": "lib.py", "content_hash": "c" * 64, "symbol_ids": [], "tombstoned": False},
    ]
    files = (
        [{"path": "lib.py", "symbol_count": 0, "chunk_count": 2, "tombstoned": False}]
        if row_written
        else [{"path": "lib.py", "symbol_count": 1, "chunk_count": 3, "tombstoned": False}]
    )
    return chunks, files


def test_a_settled_file_that_declares_no_definition_is_not_a_retirement() -> None:
    chunks, files = _after_a_replacement(row_written=True)
    ch = _CH(chunks, files)
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    got = asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["lib.py"], "m"))
    # the definitions are tombstones because the publication that retired them has written
    # the file row too: the row says the file declares none, and the pair is settled
    assert got == set()
    (_chunks_sql, _cp), (files_sql, _fp) = ch.calls
    assert "tombstoned_at IS NULL AND symbol_count > 0" in files_sql
    assert "chunk_count" not in files_sql


def test_the_same_publication_read_before_its_file_row_is_a_retirement() -> None:
    chunks, files = _after_a_replacement(row_written=False)
    ch = _CH(chunks, files)
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    got = asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["lib.py"], "m"))
    # the row still declares the function the tombstones retired: the publication has not
    # replaced it yet, so the path is mid-publish and the diff must not trust it
    assert got == {"lib.py"}


def test_a_live_file_row_over_retired_chunks_is_the_path_the_read_names() -> None:
    ch = _CH(
        chunks=[
            {"path": "a.py", "content_hash": "a" * 64, "symbol_ids": ["s1"], "tombstoned": True},
            {"path": "b.py", "content_hash": "b" * 64, "symbol_ids": ["s2"], "tombstoned": True},
        ],
        files=[{"path": "a.py", "symbol_count": 3, "chunk_count": 4, "tombstoned": False}],
    )
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    got = asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["a.py", "b.py"], "m"))
    # b.py's chunks are retired but no live file row declares definitions there: no file row
    # to be mid-publish over, so it is not the answer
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
    # the second read asks about the paths the first one left with no live definition chunk
    assert files_params == {"org": "acme", "ns": "code-x", "paths": ["a.py", "b.py"]}


def test_a_settled_namespace_runs_the_file_row_read_no_time() -> None:
    ch = _CH()
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    assert (
        asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", ["a.py"], "m")) == set()
    )
    assert len(ch.calls) == 1


def test_the_chunk_read_is_bounded_by_five_hundred_paths_a_statement() -> None:
    ch = _CH()
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    paths = [f"pkg/p{i}.py" for i in range(1200)]
    asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", paths, "m"))
    assert [len(params["paths"]) for _, params in ch.calls] == [500, 500, 200]


def test_no_paths_asks_nothing() -> None:
    ch = _CH()
    repo: CodeRepo = CodeRepo(ch)  # type: ignore[arg-type]
    assert asyncio.run(repo.paths_with_retired_definitions("acme", "code-x", [], "m")) == set()
    assert ch.calls == []

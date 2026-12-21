"""Every read of a chunk table is classified. A statement that reads a branch's chunk rows
goes through `chunk_query_all` / `chunk_query_one` (`content_store`), which leave a branch
with rows of its own the statement as written and give a shared branch the view of its
repository's store. A statement that runs another way is listed here, with why it needs no
view, or the test fails: a new chunk read cannot read a shared branch's namespace as empty."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.code.domain.index import repos
from server.code.store.index import content_store

_ROOT = Path(__file__).resolve().parents[2]
_CHUNK = re.compile(
    r"code_chunks|code_vector_table|_chunk_table\(|grep_sql\.|newest_live|\{table\}|\{t\.table\}"
)
_CALLS = {"query_all", "query_one", "execute", "command", "query"}

# "module:function" -> why the statement it runs needs no view of the store.
_STORE = (
    "reads the store's partition itself, and takes the member's lines after (with_member_lines)"
)
_ALL = "works over the rows of every namespace, the store's included"
_CLASSIFIED: dict[str, str] = {
    "server/code/store/index/search.py:vector_search_chunks": _STORE,
    "server/code/store/index/search.py:vector_shortlist_ids": _STORE,
    "server/code/store/index/embed_queue.py:pending_embed_keys": _ALL,
    "server/code/store/index/embed_queue.py:live_stub_keys": _ALL,
    "server/code/store/index/embed_queue.py:pending_embed_rows_by_keys": _ALL,
    "server/code/store/index/compaction.py:distinct_keys": _ALL,
    "server/code/store/index/compaction.py:optimize_final": _ALL,
    "server/code/store/index/prefix_twin.py:fill_twin": _ALL,
    "server/code/store/index/search.py:exact_rerank_by_ids": _STORE,
    "server/code/store/index/content_store.py:_with_the_stores_vectors": "reads the store's own rows",
    "server/code/store/index/content_store.py:own_chunk_rows": "binds the branch's view itself",
    "server/code/store/index/content_store.py:drop_chunk_rows": "deletes the branch's own rows",
    "server/code/app/index/store_sweep.py:_free": "frees the store's own rows",
    "server/code/app/index/store_sweep.py:free_org": "lists the stores themselves",
}


def _statements() -> Iterator[str]:
    for path in sorted((_ROOT / "server").rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        if not rel.startswith(("server/code/", "server/cli/code")):
            continue
        src = path.read_text(encoding="utf-8")
        if not _CHUNK.search(src):
            continue
        for fn in ast.walk(ast.parse(src)):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in _CALLS
                    and re.search(r"(^|\.)_?ch$", ast.unparse(node.func.value))
                    and _CHUNK.search(ast.get_source_segment(src, node) or "")
                ):
                    yield f"{rel}:{fn.name}"


def test_every_statement_that_reads_a_chunk_table_is_classified() -> None:
    unclassified = sorted(set(_statements()) - _CLASSIFIED.keys())
    assert not unclassified, (
        "a statement reads a chunk table without `chunk_query_*`; route it through "
        f"content_store or classify it with a reason: {unclassified}"
    )


def test_a_classified_entry_names_a_statement_that_exists() -> None:
    assert not sorted(_CLASSIFIED.keys() - set(_statements()))


def test_a_branch_with_rows_of_its_own_reads_the_statement_it_was_given() -> None:
    sql = "SELECT count() FROM loom.code_chunks FINAL WHERE org = {org:String}"
    params = {"org": "o"}
    assert content_store.ChunkSource("o", "n").bind(sql, params) == (sql, params)


def test_a_shared_branch_reads_the_store_through_its_member_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(repos, "_content_stores", {("o", "n"): "crs-x"})
    src = content_store.chunk_source("o", "n")
    sql = "SELECT 1 FROM loom.code_chunks FINAL WHERE namespace = {ns:String}"
    bound, params = src.bind(sql, {"ns": "n"})
    assert "loom.code_chunk_members" in bound and "loom.code_chunks AS c FINAL" in bound
    assert params == {"ns": "n", "org": "o", "content_store": "crs-x", "content_member": "n"}
    assert "namespace = {ns:String}" in bound, "the statement keeps its own predicate"

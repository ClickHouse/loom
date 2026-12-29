"""Every statement that reads or writes a chunk table is classified. A statement that reads a
branch's chunk rows goes through `chunk_query_all` / `chunk_query_one` (`content_store`),
which leave a branch with rows of its own the statement as written and give a shared branch
the view of its repository's store; a write goes through `write_chunk_rows`. A statement that
runs another way is listed here, with what it does for a shared branch, or the test fails: a
new chunk statement cannot read a shared branch's namespace as empty or write a row the store
does not hold."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.code.domain.index import repos
from server.code.store.index import content_store

_ROOT = Path(__file__).resolve().parents[2]
# A chunk table named in a statement, or a builder of one.
_CHUNK = re.compile(
    r"code_chunks|code_chunk_members|code_vector_table|_chunk_table\(|chunk_tables\(|grep_sql\.|"
    r"_function_chunks|_rows_of\(|\bfill_sql"
)
# The code plane also names a table by a variable.
_LOCAL = re.compile(r"newest_live|\{table\}|\{t\.table\}")
# The calls that send a statement: the clients' own, the sliced read and the repository insert.
_CALLS = {
    "query_all",
    "query_one",
    "query",
    "execute",
    "command",
    "stream",
    "insert",
    "insert_rows",
    "query_all_sliced",
    "mutate_org",  # its statement is its second argument
}

# "module:function" -> what the statements it sends do for a shared branch.
_STORE = (
    "reads the store's partition itself, limited to the member's chunks "
    "(`namespace_sql`), and takes the member's lines after (`with_member_lines`)"
)
_VIEW = "reads through the branch's view of the store (`bind`)"
_ALL = "works over the rows of every namespace, the store's included"
_OWN = "acts on the branch's own rows: a shared branch has none"
_CLASSIFIED: dict[str, str] = {
    "server/code/store/index/search.py:calibration_units": _VIEW,
    "server/code/store/index/search.py:lexical_candidate_counts": _VIEW,
    "server/code/store/index/search.py:vector_search_chunks": _STORE,
    "server/code/store/index/search.py:chunk_rows": _STORE,  # the statement it sends
    "server/code/store/index/preview_rows.py:candidates": _VIEW,
    "server/core/vectors/index/class_store.py:fill": (
        "copies the namespace's own rows into the class's graph, which a shared branch's search "
        "never asks"
    ),
    "server/code/store/index/search.py:vector_shortlist_ids": _STORE,
    "server/code/store/index/search.py:exact_rerank_by_ids": _STORE,
    "server/code/store/index/embed_queue.py:pending_embed_chunks": (
        "reads the store's rows of the chunks the member names, with their own versions "
        "(`namespace_sql`): the rows it returns are the store's, and the vector goes back to them"
    ),
    "server/code/store/index/embed_queue.py:pending_embed_keys": _ALL,
    "server/code/store/index/embed_queue.py:live_stub_keys": _ALL,
    "server/code/store/index/embed_queue.py:pending_embed_rows_by_keys": _ALL,
    "server/code/store/index/compaction.py:distinct_keys": _ALL,
    "server/code/store/index/compaction.py:optimize_final": _ALL,
    "server/code/store/index/prefix_twin.py:purge_twin": (
        "deletes superseded twin rows of the namespace the pass serves: a shared branch has none"
    ),
    "server/code/store/index/prefix_twin.py:fill_twin": (
        "fills the twin of the namespace it is given: the command names the store of a shared "
        "branch, the pin its own namespace after the copy"
    ),
    "server/code/store/index/content_store.py:own_chunk_rows": "binds the branch's view itself",
    "server/code/store/index/content_store.py:holds_own_rows": (
        "asks whether a configuration entry holds rows of its own, which decides its route"
    ),
    "server/code/store/index/content_store.py:store_tables": (
        "lists the tables that hold chunk rows, from the live schema"
    ),
    "server/code/store/index/content_store.py:holds_member_rows": (
        "asks whether a configuration entry holds member rows, which decides its route"
    ),
    "server/code/store/index/content_store.py:member_stores": (
        "asks which store holds the chunks a configuration entry's member rows name, which "
        "decides its route"
    ),
    "server/code/store/index/content_store.py:drop_chunk_rows": _OWN,
    "server/code/store/index/content_store.py:write_chunk_rows": (
        "the write: member rows and the store's rows of new chunks for a shared branch"
    ),
    "server/code/store/index/content_store.py:write_model_rows": (
        "the write of a re-embed: the store's rows alone for a shared branch"
    ),
    "server/code/store/index/content_store.py:naming_branches": (
        "reads the member rows of the branches it is given that name the store rows it is given"
    ),
    "server/code/store/index/content_store.py:own_tombstones": (
        "reads the branch's member retirements as they stand and writes them as chunk "
        "tombstones of its own, for a pin"
    ),
    "server/code/store/index/files.py:live_member_rows_for_path": (
        "reads the branch's own member rows as they stand, so that the file's reconcile retires "
        "them (a member row alone does not show in a view)"
    ),
    "server/code/store/index/base.py:_fenced_insert": "the insert itself: routes rows to their table",
    "server/code/app/index/scip_delta.py:_publish": "writes symbols and edges, never chunks",
    "server/code/app/index/store_sweep.py:_free_claimed": "frees the store's own rows",
    "server/code/app/index/paths_apply.py:_apply_chunks": (
        "writes the rows a shipment gives its entry, under its own namespace: an entry another "
        "instance ships to is added with rows of its own and never shares"
    ),
    "server/code/app/index/store_sweep.py:held_stores": "lists the stores themselves",
    "server/code/app/index/store_fill.py:_newest": "reads the newest version of the index's own rows",
    "server/code/app/index/store_fill.py:_next_batch": (
        "lists the files of the index's own rows newer than the marker"
    ),
    "server/code/app/index/store_fill.py:_page": (
        "reads the index's own rows and its member rows, and writes its member rows"
    ),
    "server/code/app/index/store_fill.py:_copy_rows": (
        "copies the index's own rows to the store inside ClickHouse"
    ),
    "server/code/workers/embed_recovery.py:_insert_replacements": (
        "writes the vector back to the row it was read from: the store's row for a store, "
        "under the store's lease and only for chunks a member names"
    ),
}


def _name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _text(fn: ast.AST, arg: ast.expr) -> str:
    """What the statement's first argument says: its own text, and the text of every value its
    name is given in the function."""
    parts = [ast.unparse(arg)]
    if isinstance(arg, ast.Name):
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign) and any(
                isinstance(n, ast.Name) and n.id == arg.id
                for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
                for n in ast.walk(t)
            ):
                parts.append(ast.unparse(node.value) if node.value else "")
        if arg.id == "table" and "table" in {a.arg for a in fn.args.args}:
            parts.append("{table}")  # a table the caller names
    return "\n".join(parts)


def _statements() -> Iterator[str]:
    for path in sorted((_ROOT / "server").rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        src = path.read_text(encoding="utf-8")
        local = rel.startswith(("server/code/", "server/cli/code"))
        for fn in ast.walk(ast.parse(src)):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if not (
                    isinstance(node, ast.Call)
                    and (
                        (isinstance(node.func, ast.Attribute) and node.func.attr in _CALLS)
                        or (isinstance(node.func, ast.Name) and node.func.id in _CALLS)
                    )
                    and node.args
                ):
                    continue
                # `query_all_sliced(client, sql, ...)`: the statement is the second argument.
                sql = (
                    node.args[1]
                    if _name(node.func) == "query_all_sliced"
                    else node.args[1 if _name(node.func) == "mutate_org" else 0]
                )
                stmt = _text(fn, sql)
                if _CHUNK.search(stmt) or (local and _LOCAL.search(stmt)):
                    yield f"{rel}:{fn.name}"


def test_every_statement_that_reads_or_writes_a_chunk_table_is_classified() -> None:
    unclassified = sorted(set(_statements()) - _CLASSIFIED.keys())
    assert not unclassified, (
        "a statement reads or writes a chunk table without `chunk_query_*` or "
        "`write_chunk_rows`; route it through content_store or classify it with what it does "
        f"for a shared branch: {unclassified}"
    )


def test_a_classified_entry_names_a_statement_that_exists() -> None:
    assert not sorted(_CLASSIFIED.keys() - set(_statements()))


def test_a_statement_sent_by_a_sliced_read_or_built_by_a_function_is_seen() -> None:
    """The forms the guard once missed: `query_all_sliced(client, sql, ...)` and a statement
    built by a function that names the table (`_function_chunks`)."""
    found = set(_statements())
    assert "server/code/store/index/embed_queue.py:pending_embed_chunks" in found
    assert "server/code/store/index/search.py:calibration_units" in found
    assert "server/code/store/index/content_store.py:write_chunk_rows" in found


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

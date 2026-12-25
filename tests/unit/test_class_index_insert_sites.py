"""Every statement under server/ that inserts into a base table of a class graph
(`classes.BASES`) is listed, and each that writes new vectors sends the batch's index rows
(`class_index.write_rows`) before it.

A defect this fails on: a new insert into `loom.session_summaries` that writes a digest to
a namespace whose conversation graph is built with no row in `loom.conversations_hnsw`: a
live digest no graph read can find until the next build.

The code tables are written through `CodeRepoBase._fenced_insert`, whose table is a
variable: `test_code_inserts_send_their_index_rows_first` checks that path.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from server.code.store.index import base as code_base
from server.core.vectors.index import class_index
from server.core.vectors.index.classes import BASES, bases_of

ROOT = Path(__file__).resolve().parents[2]

# (file, function) of each insert that writes vectors, and why its rows get their index
# rows first.
SITES: dict[tuple[str, str], str] = {
    ("server/identity/app/namespace_catalog.py", "write_category"): (
        "a registered category, once its version is set"
    ),
    ("server/memory/store/summary_sources.py", "_send_fenced"): (
        "a session digest under the ClickHouse authority, inside the refusal fence"
    ),
    ("server/memory/store/summary_sources.py", "_send_delivered"): (
        "a session digest under the Postgres authority, inside the delivery lease"
    ),
    ("server/knowledge/store/conversations.py", "insert_embedding"): (
        "a turn conversation.append embeds and a compaction summary; the resend after a "
        "shared flush failed sends the same row"
    ),
    ("server/memory/app/projections.py", "write_entity_vectors"): (
        "the entity edges of a memory write"
    ),
    ("server/cli/import_clickgap.py", "_clickgap_write_entity_vectors"): (
        "the entity edges of an archive import"
    ),
    ("server/tracker/store/embed.py", "insert_rows"): "the tracker embed pass's items",
}

# Inserts that copy a stored row, or retire one, and send no index rows: the build's
# next audit counts a copy whose base row is no longer live at its version.
NO_INDEX_ROWS: dict[tuple[str, str], str] = {
    ("server/knowledge/store/conversations.py", "_embedding_versions"): (
        "a saved-message mark: the same turn at its own `ts`, so the copy stays live"
    ),
    ("server/knowledge/store/conversations.py", "_reconcile_sql"): (
        "a turn handed to another agent's copy or tombstoned; the copy in the old agent's "
        "scope is dead and the build's audit counts it"
    ),
    ("server/memory/store/embeddings.py", "tombstone_entity_vectors_for_keys"): (
        "a tombstone, which takes no index row"
    ),
}

_TABLES = {f"loom.{table}" for table in BASES}
_INSERT = re.compile(r"\bINSERT\s+INTO\s+(loom\.\w+)")


def _text(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(p.value) for p in node.values if isinstance(p, ast.Constant))
    return ""


def _constants(tree: ast.Module) -> dict[str, str]:
    """Each module-level name bound to a string literal."""
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name) and isinstance(node.value.value, str):
                    found[target.id] = node.value.value
    return found


def _inserts(node: ast.AST, constants: dict[str, str]) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "insert" and node.args:
            first = node.args[0]
            name = first.id if isinstance(first, ast.Name) else ""
            return (_text(first) or constants.get(name, "")) in _TABLES
        return False
    found = _INSERT.search(_text(node))
    return bool(found and found.group(1) in _TABLES)


def _copies(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name == "write_rows"


def _sites(path: Path, root: Path) -> dict[tuple[str, str], bool]:
    """The functions of `path` that insert into a base table, each with whether a
    `write_rows` call comes before every insert in the function's source order."""
    rel = str(path.relative_to(root))
    tree = ast.parse(path.read_text())
    constants = _constants(tree)
    found: dict[tuple[str, str], bool] = {}

    def visit(node: ast.AST, function: ast.AST | None, name: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function, name = node, node.name
        if _inserts(node, constants):
            assert function is not None, f"{rel}: an insert at module level"
            here = (node.lineno, node.col_offset)  # type: ignore[attr-defined]
            before = [
                n
                for n in ast.walk(function)
                if _copies(n) and (n.lineno, n.col_offset) < here  # type: ignore[attr-defined]
            ]
            found[(rel, name)] = found.get((rel, name), True) and bool(before)
        if isinstance(node, ast.JoinedStr):
            return
        for child in ast.iter_child_nodes(node):
            visit(child, function, name)

    visit(tree, None, "")
    return found


def _every_site(root: Path = ROOT) -> dict[tuple[str, str], bool]:
    found: dict[tuple[str, str], bool] = {}
    for path in sorted((root / "server").rglob("*.py")):
        found |= _sites(path, root)
    return found


def test_every_insert_into_a_base_table_is_listed_and_sends_its_index_rows_first() -> None:
    found = _every_site()
    assert set(found) == set(SITES) | set(NO_INDEX_ROWS)
    assert not set(SITES) & set(NO_INDEX_ROWS)
    late = [site for site in SITES if not found[site]]
    assert not late, f"insert before class_index.write_rows: {late}"
    assert all(SITES.values()) and all(NO_INDEX_ROWS.values())


def test_a_planted_insert_fails_the_scan(tmp_path: Path) -> None:
    (tmp_path / "server").mkdir()
    (tmp_path / "server" / "planted.py").write_text(
        "TABLE = 'loom.categories'\n"
        "async def sneak(ch):\n    await ch.insert(TABLE, [], settings={})\n"
        "async def raw(ch):\n    await ch.execute('INSERT INTO loom.code_answers SELECT 1')\n"
    )
    assert _every_site(tmp_path) == {
        ("server/planted.py", "sneak"): False,
        ("server/planted.py", "raw"): False,
    }


def test_the_code_repo_indexes_exactly_the_code_base_tables() -> None:
    assert code_base._INDEXED == {f"loom.{spec.table}": spec.table for spec in bases_of("code")}
    assert set(code_base._INDEXED.values()) == {"code_chunks", "code_summaries", "code_answers"}


class _Client:
    def __init__(self, calls: list[tuple[str, str]]) -> None:
        self.calls = calls

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.calls.append(("insert", table))


@pytest.mark.asyncio
async def test_code_inserts_send_their_index_rows_first(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []

    async def write_rows(base: str, rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        calls.append(("index", base))

    monkeypatch.setattr(class_index, "write_rows", write_rows)
    repo = code_base.CodeRepoBase(_Client(calls))  # type: ignore[arg-type]
    row = {"org": "acme", "namespace": "webapp"}
    await repo._fenced_insert("loom.code_summaries", [row])
    await repo._fenced_insert("loom.code_chunks_prefix", [row])
    await repo._fenced_insert("loom.code_index_state", [row])
    assert calls == [
        ("index", "code_summaries"),
        ("insert", "loom.code_summaries"),
        ("insert", "loom.code_chunks_prefix"),
        ("insert", "loom.code_index_state"),
    ]

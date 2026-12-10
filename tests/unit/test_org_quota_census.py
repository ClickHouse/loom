"""Every write that can add a live memory or knowledge source under the ClickHouse
authority passes an org-limit check (`server.core.org_quota`): the census lists each
place in server/ that names loom.memory or loom.documents in a write, and every caller of
the documents insert funnel names the sources it adds."""

from __future__ import annotations

import ast
import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
TABLES = {"loom.memory", "loom.documents"}
_INSERT_LITERAL = re.compile(r"INSERT INTO loom\.(memory|documents)\b(?!_)")

# (file, function, callee) → why it is checked or adds no live head.
SITES: dict[tuple[str, str, str], str] = {
    ("memory/store/inserts.py", "insert_memory_versions", "ch.insert"): (
        "checked: write_fence.checked_write under the ClickHouse authority; under the "
        "Postgres authority it publishes rows its commit already admitted"
    ),
    ("knowledge/store/documents.py", "publish", "ch.insert"): (
        "checked: insert_many takes sources_added before it publishes; the Postgres "
        "authority's delivery publishes rows its commit already admitted"
    ),
}
# Writers that take the table as an argument and only tombstone or clear rows.
NOT_ADDING = {"tombstone_scoped", "delete_scoped", "count_then_mutate"}
# Names that list the tables without writing them.
NOT_WRITES = {"Substrate", "register", "RetentionTarget"}


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {c: node for node in ast.walk(tree) for c in ast.iter_child_nodes(node)}


def _function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while node in parents and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        node = parents[node]
    return getattr(node, "name", "<module>")


def table_writes(root: Path = SERVER) -> set[tuple[str, str, str]]:
    """(file, function, callee) of every call naming loom.memory or loom.documents and
    every INSERT literal into them."""
    found = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        parents = _parents(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            call = parents.get(node)
            named = node.value in TABLES and isinstance(call, ast.Call)
            if not named and not _INSERT_LITERAL.search(node.value):
                continue
            callee = ast.unparse(call.func) if isinstance(call, ast.Call) else "<sql>"
            if callee.rsplit(".", 1)[-1] in NOT_WRITES | NOT_ADDING:
                continue
            found.add((str(path.relative_to(root)), _function(node, parents), callee))
    return found


def documents_inserts_without_sources_added(root: Path = SERVER) -> list[str]:
    """Calls of the documents insert funnel that do not name `sources_added`."""
    missing = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text())
        own = path.relative_to(root).as_posix() == "knowledge/store/documents.py"
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            f = node.func
            funnel = (
                isinstance(f, ast.Attribute)
                and f.attr in ("insert_one", "insert_many")
                and isinstance(f.value, ast.Name)
                and f.value.id in ("documents_repo", "documents")
            ) or (own and isinstance(f, ast.Name) and f.id == "insert_many")
            if funnel and not any(k.arg == "sources_added" for k in node.keywords):
                missing.append(f"{path.relative_to(root)}:{node.lineno}")
    return missing


def test_every_write_of_a_live_head_is_checked() -> None:
    assert table_writes() == set(SITES)


def test_every_documents_insert_names_the_sources_it_adds() -> None:
    assert documents_inserts_without_sources_added() == []


def test_the_census_finds_an_unchecked_write(tmp_path: Path) -> None:
    (tmp_path / "w.py").write_text(
        "async def f(ch):\n"
        "    await ch.insert('loom.documents', [])\n"
        "    await ch.command('INSERT INTO loom.memory SELECT 1')\n"
        "    await documents_repo.insert_one(row, over=0)\n"
    )
    assert table_writes(tmp_path) == {("w.py", "f", "ch.insert"), ("w.py", "f", "ch.command")}
    assert documents_inserts_without_sources_added(tmp_path) == ["w.py:4"]

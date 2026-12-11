"""Every write that can add a live memory or knowledge source under the ClickHouse
authority passes an org-limit check (`server.core.org_quota`): the census lists each
place in server/ that names loom.memory or loom.documents in a write, and every caller of
the documents insert funnel names the sources it adds."""

from __future__ import annotations

import ast
import functools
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


@functools.cache
def _parsed(path: Path) -> tuple[str, ast.Module]:
    source = path.read_text()
    return source, ast.parse(source)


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
        _source, tree = _parsed(path)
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
        _source, tree = _parsed(path)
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


# Under the Postgres authority: every statement that writes or deletes a memory or
# knowledge head runs in a function that applies its change to the org's usage counters
# (`usage_counts.apply`), or is listed here with why it needs none.
_PG_HEAD_WRITE = re.compile(
    r"(?:INSERT INTO|UPDATE|DELETE FROM)\s+loom\.(?:(?:memory_current|knowledge_heads)\b|\{table\})"
)
PG_SITES: dict[tuple[str, str], str] = {
    ("memory/store/pg_memory.py", "redact"): (
        "liveness-neutral: a redaction scrubs a head's text and keeps its tombstoned_at"
    ),
    ("cli/authority_mover.py", "copy_scope"): (
        "covered by the recount: the pre-copy Postgres serves no write, and its "
        "org_usage_counts is empty by design"
    ),
    ("core/authority_copy.py", "_forget"): (
        "covered by the recount: the pre-copy Postgres serves no write"
    ),
    ("cli/cell_control.py", "clear_state"): "the cell's own tables, no head table",
    ("memory/app/reembed.py", "delete_off_model"): "ClickHouse tables, not Postgres heads",
    ("memory/app/reembed.py", "in_database_sql"): "ClickHouse tables, not Postgres heads",
}


def pg_head_writes(root: Path = SERVER) -> dict[tuple[str, str], bool]:
    """(file, function) of every head statement, its text or the module constant that
    holds it → whether the function applies a usage change."""
    found: dict[tuple[str, str], bool] = {}
    for path in sorted(root.rglob("*.py")):
        source, tree = _parsed(path)
        parents = _parents(tree)
        constants = {
            t.id
            for node in tree.body
            if isinstance(node, ast.Assign) and _PG_HEAD_WRITE.search(ast.unparse(node.value))
            for t in node.targets
            if isinstance(t, ast.Name)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                hit = bool(_PG_HEAD_WRITE.search(ast.unparse(node)))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                hit = not isinstance(parents.get(node), ast.JoinedStr) and bool(
                    _PG_HEAD_WRITE.search(node.value)
                )
            else:
                hit = isinstance(node, ast.Name) and node.id in constants
            fn = _function(node, parents)
            if not hit or fn == "<module>":
                continue
            outer = node
            while not isinstance(outer, (ast.FunctionDef, ast.AsyncFunctionDef)):
                outer = parents[outer]
            body = ast.get_source_segment(source, outer) or ""
            found[(str(path.relative_to(root)), fn)] = "usage_counts.apply(" in body
    return found


def test_every_postgres_head_write_applies_its_usage_change() -> None:
    found = pg_head_writes()
    unapplied = {site for site, applied in found.items() if not applied}
    assert unapplied == set(PG_SITES)
    assert {site for site, applied in found.items() if applied} == {
        ("memory/store/pg_memory.py", "commit_versions"),
        ("knowledge/store/pg_documents.py", "commit"),
        ("knowledge/store/pg_documents.py", "drop_unbacked"),
        ("knowledge/store/pg_documents.py", "drop_version"),
        ("erasure/store/steps_pg.py", "_erase_page"),
        ("erasure/store/steps_pg.py", "_erase_knowledge_once"),
    }


def test_the_postgres_census_finds_an_unapplied_head_write(tmp_path: Path) -> None:
    (tmp_path / "w.py").write_text(
        "_ADD = 'INSERT INTO loom.memory_current (org) VALUES ($1)'\n"
        "async def add(conn):\n"
        "    await conn.execute(_ADD, 'o')\n"
        "async def drop(conn, table):\n"
        "    await conn.execute(f'DELETE FROM loom.{table} WHERE org = $1', 'o')\n"
        "async def flip(conn):\n"
        "    await conn.execute('UPDATE loom.knowledge_heads SET deleted = true')\n"
        "    await usage_counts.apply(conn, 'o', 'documents', -1, key='k')\n"
    )
    assert pg_head_writes(tmp_path) == {
        ("w.py", "add"): False,
        ("w.py", "drop"): False,
        ("w.py", "flip"): True,
    }

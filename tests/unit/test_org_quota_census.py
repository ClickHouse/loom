"""Under the Postgres authority every statement that writes or deletes a memory or
knowledge head applies its change to the org's usage counters (`server.core.usage_counts`),
and on a ClickHouse-only deployment no process reads or writes `loom.org_usage`."""

from __future__ import annotations

import ast
import functools
import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[2] / "server"
_ORG_USAGE = re.compile(r"\bloom\.org_usage\b(?![_.])")  # not its counters or metrics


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


def test_only_the_erasure_census_names_loom_org_usage() -> None:
    """A ClickHouse-only deployment holds no org to a memories or documents limit, so no
    process counts into the table or reads it; the census keeps its entry while the table
    exists."""
    naming = sorted(
        str(path.relative_to(SERVER))
        for path in SERVER.rglob("*.py")
        if _ORG_USAGE.search(_parsed(path)[0])
    )
    assert naming == ["erasure/store/census.py"]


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

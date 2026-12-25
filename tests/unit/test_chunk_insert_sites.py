"""Every statement under server/ that makes a chunk of `loom.chunks` live is listed
with the reason its copy row and its index row are written first, and is reached only
through `server/knowledge/app/chunk_writes.py`.

A defect this fails on: a new insert into `loom.chunks`, or a second caller of one of
the listed statements, that writes a chunk with no row in `loom.chunk_ivf`, or to a
namespace whose method is `hnsw` with no row in `loom.chunk_vectors`: a live chunk a
read of either table misses. A delete of supersession rows that makes no chunk live is
listed with its one caller too.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRITES = "server/knowledge/app/chunk_writes.py"

# (file, function) of each statement, and why no chunk it makes live lacks a copy or an
# index row.
SITES: dict[tuple[str, str], str] = {
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "the batch insert of knowledge.add, knowledge.upsert, knowledge.bulk_add and an "
        "ingest's publish: chunk_writes.insert_chunks inserts the batch's copy rows, then "
        "its index rows, first"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "a move's copy into another namespace: chunk_writes.copy_revision copies the same "
        "rows' copy rows, then their index rows, first, with one INSERT ... SELECT each"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "a tag rewrite's copy of many documents to their new versions in the namespace: "
        "chunk_writes.copy_revisions copies the same rows' copy rows, then their index "
        "rows, first, inside ClickHouse"
    ),
    ("server/knowledge/store/restore.py", "unretire"): (
        "no insert: a restore deletes the supersession rows of retired ingestions, which "
        "makes their chunks live; chunk_writes.unretire fills their index rows first, "
        "and their copy rows were kept when they were retired"
    ),
    ("server/knowledge/store/retired_purge.py", "delete_supersessions"): (
        "no insert, and no chunk made live: the purge deletes the supersession rows of "
        "versions whose chunk rows its statement before deleted, so no copy or index row "
        "is owed"
    ),
    ("server/knowledge/store/document_purge.py", "_purge_slice"): (
        "no insert, and no chunk made live: a removed document's purge deletes the "
        "supersession rows of versions whose chunk rows the step before deleted"
    ),
    ("server/knowledge/store/document_purge.py", "purge_revisions"): (
        "no insert, and no chunk made live: a purge of named revisions below a document's "
        "head deletes the supersession rows of versions whose chunk rows "
        "chunks.delete_versions deleted just before, and never names the head"
    ),
}
# The one caller of each listed function.
CALLERS = {name: WRITES for _, name in SITES} | {
    "delete_supersessions": "server/knowledge/workers/retired_purge.py",
    "_purge_slice": "server/knowledge/store/document_purge.py",
    "purge_revisions": "server/knowledge/app/speaker_documents.py",
}
# The file that defines each listed function.
DEFINED = {name: path for path, name in SITES}

_INSERT = re.compile(r"\bINSERT\s+INTO\s+loom\.chunks\b")
_UNRETIRE = re.compile(r"\bDELETE\s+FROM\s+(?:loom\.chunk_supersessions|\{SUPERSESSIONS_TABLE\})")


def _text(node: ast.AST) -> str:
    """A string literal's text, an f-string's with each expression as `{source}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value)
            if isinstance(part, ast.Constant)
            else "{" + ast.unparse(part.value) + "}"  # type: ignore[attr-defined]
            for part in node.values
        )
    return ""


def _writes_chunks(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "insert" and node.args:
            return _text(node.args[0]) == "loom.chunks"
        return False
    text = _text(node)
    return bool(_INSERT.search(text) or _UNRETIRE.search(text))


def _sites(path: Path) -> set[tuple[str, str]]:
    """The functions of `path` that hold a statement which makes a chunk live; a
    statement at module level is reported under ''."""
    tree = ast.parse(path.read_text())
    rel = str(path.relative_to(ROOT))
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node.name
        if _writes_chunks(node):
            found.add((rel, function))
        if isinstance(node, ast.JoinedStr):
            return  # its parts are fragments of the one statement
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "")
    return found


def test_every_insert_into_loom_chunks_is_listed() -> None:
    found: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        found |= _sites(path)
    assert found == set(SITES)
    assert all(reason for reason in SITES.values())


def _imported(tree: ast.Module) -> dict[str, str]:
    """Each name the file binds only by absolute imports of one module, to that module's
    file: `from server.x import y as z` binds `z` to server/x/y.py. A name it also binds
    otherwise (another module, a relative import, an assignment, a parameter, a
    definition) maps to nothing, so a call through it counts."""
    bound: dict[str, set[str]] = defaultdict(set)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                module = f"{node.module}.{alias.name}" if node.module and not node.level else ""
                bound[alias.asname or alias.name].add(module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound[alias.asname or alias.name.split(".")[0]].add(
                    alias.name if alias.asname else ""
                )
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound[node.id].add("")
        elif isinstance(node, ast.arg):
            bound[node.arg].add("")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound[node.name].add("")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound[node.name].add("")
    return {
        name: next(iter(modules)).replace(".", "/") + ".py"
        for name, modules in bound.items()
        if len(modules) == 1 and "" not in modules
    }


def _renamed(tree: ast.Module) -> dict[str, str]:
    """Each name the file gives a listed function by importing it under another name
    from the module that defines it: `from server.x.y import f as g` maps `g` to `f`."""
    renamed: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            path = node.module.replace(".", "/") + ".py"
            for alias in node.names:
                if alias.asname and DEFINED.get(alias.name) == path:
                    renamed[alias.asname] = alias.name
    return renamed


def test_a_receiver_resolves_only_through_one_absolute_import() -> None:
    tree = ast.parse(
        "from server.knowledge.store import document_purge as dp\n"
        "from server.knowledge.app import speaker_documents as docs\n"
        "import server.knowledge.store.chunks as chunks_repo\n"
        "from server.knowledge.store import retired_purge as store\n"
        "from server.knowledge.store import restore as by_parameter\n"
        "from server.knowledge.store import vector_copy as by_assignment\n"
        "from server.knowledge.store import vector_index as by_definition\n"
        "from server.knowledge.store import chunks as by_handler\n"
        "from . import sibling\n"
        "def f(by_parameter):\n"
        "    from server.knowledge.store import speaker_matches as store\n"
        "    by_assignment = dp\n"
        "    try:\n"
        "        pass\n"
        "    except Exception as by_handler:\n"
        "        pass\n"
        "class by_definition: ...\n"
    )
    assert _imported(tree) == {
        "dp": "server/knowledge/store/document_purge.py",
        "docs": "server/knowledge/app/speaker_documents.py",
        "chunks_repo": "server/knowledge/store/chunks.py",
    }


def test_a_listed_function_imported_under_another_name_is_renamed_to_it() -> None:
    tree = ast.parse(
        "from server.knowledge.store.document_purge import purge_revisions as purge\n"
        "from server.knowledge.store.chunks import insert_chunks\n"
        "from server.knowledge.app.speaker_documents import purge_revisions as wrapped\n"
    )
    assert _renamed(tree) == {"purge": "purge_revisions"}


def test_each_listed_statement_has_one_caller() -> None:
    """No second path reaches a listed statement: a call of it anywhere but its one
    caller could make a chunk live with no copy or index row. A call through a name the
    file binds only to another module (`chunk_writes.insert_chunks`, a wrapper of the
    same name) calls that module's function, not the statement; a call through a name
    the imports do not resolve to one module counts, and so does a listed function
    imported under another name."""
    assert len(DEFINED) == len(SITES), "the caller check keys listed statements by name"
    callers: dict[str, set[str]] = {name: set() for name in CALLERS}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        tree = ast.parse(path.read_text())
        imported, renamed = _imported(tree), _renamed(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute):
                name = func.attr
            else:
                name = getattr(func, "id", "")
                name = renamed.get(name, name)
            if name not in callers:
                continue
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                module = imported.get(func.value.id)
                if module is not None and module != DEFINED[name]:
                    continue
            callers[name].add(rel)
    assert callers == {name: {only} for name, only in CALLERS.items()}

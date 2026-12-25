"""Every statement under server/ that makes a chunk of `loom.chunks` live is listed
with the reason its index row is written first, and is reached only through
`server/knowledge/app/chunk_writes.py`.

A defect this fails on: a new insert into `loom.chunks`, or a second caller of one of
the listed statements, that writes a chunk to a namespace whose method is `hnsw` with
no row in `loom.chunk_vectors`: a live chunk no index search can find. A delete of
supersession rows that makes no chunk live is listed with its one caller too.
"""

from __future__ import annotations

import ast
import re

from tests.unit._insert_sites import ROOT, server_sites

WRITES = "server/knowledge/app/chunk_writes.py"

# (file, function) of each statement, and why no chunk it makes live lacks an index row.
SITES: dict[tuple[str, str], str] = {
    ("server/knowledge/store/chunks.py", "insert_chunks"): (
        "the batch insert of knowledge.add, knowledge.upsert, knowledge.bulk_add and an "
        "ingest's publish: chunk_writes.insert_chunks inserts the batch's index rows first"
    ),
    ("server/knowledge/store/chunks.py", "copy_revision"): (
        "a move's copy into another namespace: chunk_writes.copy_revision copies the same "
        "rows into the index first, with one INSERT ... SELECT"
    ),
    ("server/knowledge/store/chunks.py", "copy_revisions"): (
        "a tag rewrite's copy of many documents to their new versions in the namespace: "
        "chunk_writes.copy_revisions copies the same rows into the index first, inside "
        "ClickHouse"
    ),
    ("server/knowledge/store/restore.py", "unretire"): (
        "no insert: a restore deletes the supersession rows of retired ingestions, which "
        "makes their chunks live; chunk_writes.unretire fills their index rows first"
    ),
    ("server/knowledge/store/retired_purge.py", "delete_supersessions"): (
        "no insert, and no chunk made live: the purge deletes the supersession rows of "
        "versions whose chunk rows its statement before deleted, so no index row is owed"
    ),
    ("server/knowledge/store/document_purge.py", "_purge_slice"): (
        "no insert, and no chunk made live: a removed document's purge deletes the "
        "supersession rows of versions whose chunk rows the step before deleted"
    ),
}
# The one caller of each listed function.
CALLERS = {name: WRITES for _, name in SITES} | {
    "delete_supersessions": "server/knowledge/workers/retired_purge.py",
    "_purge_slice": "server/knowledge/store/document_purge.py",
}

_UNRETIRE = re.compile(r"\bDELETE\s+FROM\s+(?:loom\.chunk_supersessions|\{SUPERSESSIONS_TABLE\})")


def test_every_insert_into_loom_chunks_is_listed() -> None:
    found, unresolved = server_sites({"loom.chunks"}, statement=_UNRETIRE)
    assert unresolved == set(), "list each client insert of an unnamed table in UNRESOLVED"
    assert found == set(SITES)
    assert all(reason for reason in SITES.values())


def test_each_listed_statement_has_one_caller() -> None:
    """No second path reaches a listed statement: a call of it anywhere but
    `chunk_writes.py` would write a chunk with no index row."""
    callers: dict[str, set[str]] = {name: set() for name in CALLERS}
    for path in sorted((ROOT / "server").rglob("*.py")):
        rel = str(path.relative_to(ROOT))
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in callers:
                continue
            # `chunk_writes.<name>(...)` is the wrapper, not the statement.
            if isinstance(func, ast.Attribute) and ast.unparse(func.value) == "chunk_writes":
                continue
            callers[name].add(rel)
    assert callers == {name: {only} for name, only in CALLERS.items()}

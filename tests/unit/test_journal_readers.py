"""Every reader and writer of a memory revision reads and writes the journal
(`loom.memory_journal`): no statement names `loom.memory_revisions`, which migration 137
emptied (storage-authority.md, "The journal and the vector stage"). And every statement
that points a delivery at a commit time writes the journal row it points at in the same
statement, the premise of the partition drop's check (`pg_journal.drop_past`)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from server.core.paths import PG_MIGRATIONS_DIR

ROOT = Path(__file__).resolve().parents[2]

# The maps that still name the emptied table, each listing every Postgres table: the
# authority migration's classes, the erasure census's tables without memory content and the
# tables an org's deletion leaves.
_CLASSIFIED = {
    ("server/core/authority_copy.py", "TABLE_CLASSES"),
    ("server/erasure/store/steps_pg.py", "PG_NO_MEMORY_CONTENT"),
    ("server/erasure/store/org_scope.py", "PG_ORG_KEPT"),
}


def _definitions(tree: ast.Module) -> list[tuple[int, int, str]]:
    """Each top-level definition's first and last line and its name."""
    spans = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            spans.append((node.lineno, node.end_lineno or node.lineno, node.name))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name):
                spans.append((node.lineno, node.end_lineno or node.lineno, target.id))
    return spans


def _naming() -> set[tuple[str, str]]:
    """Each file and top-level definition of `server/` with a string naming the table."""
    found = set()
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if "memory_revisions" not in text:
            continue
        tree = ast.parse(text)
        spans = _definitions(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and "memory_revisions" in str(node.value):
                name = next(
                    (n for first, last, n in spans if first <= node.lineno <= last), "<module>"
                )
                found.add((path.relative_to(ROOT).as_posix(), name))
    return found


def test_no_statement_names_the_revisions_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the maps that classify every Postgres table name it; no statement does, and the
    payload clearing pass that nulled its payloads is gone with its setting."""
    assert _naming() == _CLASSIFIED
    assert not (ROOT / "server/memory/workers/pg_payload_clear.py").exists()
    from server.settings import Settings
    from server.settings._env import unknown_env_keys

    assert not {f for f in Settings.model_fields if f.startswith("pg_payload_clear")}
    # A deployment that still sets the removed settings boots and is warned, never refused.
    removed = ["LOOM_PG_PAYLOAD_CLEAR_ENABLED", "LOOM_PG_PAYLOAD_CLEAR_INTERVAL_SECONDS"]
    for name in removed:
        monkeypatch.setenv(name, "1")
    assert set(removed) <= set(unknown_env_keys(Settings.model_fields, None))
    Settings()


def test_the_revisions_are_emptied_after_the_journal_takes_what_it_needs() -> None:
    """Migration 137 points each older build's delivery at a journal copy, hands the audit
    row a delivery pointed at no row owes to the audit outbox and raises the floors, all
    read from the revisions, before it truncates them."""
    sql = re.sub(
        r"--[^\n]*", "", (PG_MIGRATIONS_DIR / "137_memory_revisions_emptied.sql").read_text()
    )
    steps = [
        "ATTACH PARTITION",
        "INSERT INTO loom.memory_journal ",
        "UPDATE loom.memory_deliveries SET committed_at = now()",
        "INSERT INTO loom.audit_outbox",
        "UPDATE loom.memory_deliveries d SET targets = d.targets & ~4",
        "INSERT INTO loom.memory_journal_floor",
        "TRUNCATE loom.memory_revisions;",
    ]
    at = [sql.index(step) for step in steps]
    assert at == sorted(at)
    assert sql.rstrip().endswith("TRUNCATE loom.memory_revisions;")


def test_every_delivery_pointed_at_a_commit_time_has_its_journal_row() -> None:
    """A delivery is written or repointed at a commit time only by a statement that also
    writes the journal row at that time: a commit (`_WRITE`) and the carry-forward. Nothing
    else stamps one, so nothing new points into a partition once its hour is past the
    horizon."""
    stamps = re.compile(
        r"INSERT INTO loom\.memory_deliveries(?: AS d)?\s*\([^)]*committed_at"
        r"|SET committed_at|committed_at = EXCLUDED\.committed_at"
    )
    found: dict[tuple[str, str], str] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        spans = _definitions(ast.parse(text))
        lines = text.splitlines()
        for match in stamps.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            first, last, name = next(s for s in spans if s[0] <= line <= s[1])
            found[(path.relative_to(ROOT).as_posix(), name)] = "\n".join(lines[first - 1 : last])
    assert sorted(found) == [
        ("server/memory/store/pg_journal.py", "_carry_forward"),
        ("server/memory/store/pg_memory.py", "_WRITE"),
    ]
    for where, source in found.items():
        assert "INSERT INTO loom.memory_journal" in source, where

"""A re-embed carries every mirrored column.

memory_embeddings is ReplacingMergeTree(version): the worker's replacement
row wins under FINAL, so any column it omits reverts to the schema DEFAULT.
source_class and verified are ranking inputs, so both must be on the carry
list or re-embedded rows read a blank class.
"""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from server.memory.store import EMBEDDING_PERSISTED_COLS, sweeps
from server.memory.workers.embedding import _carry_signals

ROOT = Path(__file__).resolve().parent.parent.parent

# Columns whose value must survive a re-embed byte-for-byte. Everything the
# ranking, the provenance gate and the conflict pass read from the row.
MIRRORED: tuple[str, ...] = (
    "source_class",
    "verified",
    "conflict_checked_at",
    "content_sha256",
    "status",
    "confidence",
    "reinforcement_count",
    "last_reinforced_at",
    "tags",
    "entities",
    "readers",
    "denied",
    "valid_at",
    "valid_to",
    "invalid_at",
    "expires_at",
    "temporal_anchor",
    "temporal_confidence",
    "source_resource_id",
    "files",
    "concepts",
    "created_at",
)


def _stub() -> dict[str, object]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "scope": "private",
        "version": 10,
        "source_class": "extracted",
        "verified": 1,
        "conflict_checked_at": "2026-09-12 10:00:00",
        "content_sha256": "c" * 64,
        "status": "active",
        "confidence": 0.7,
        "reinforcement_count": 4,
        "readers": ["u-9"],
        "denied": ["u-3"],
    }


def test_carry_signals_keeps_provenance_attestation_and_conflict_stamp():
    carried = _carry_signals(_stub())
    assert carried["source_class"] == "extracted"
    assert carried["verified"] == 1
    assert carried["conflict_checked_at"] == "2026-09-12 10:00:00"
    assert carried["content_sha256"] == "c" * 64
    assert carried["status"] == "active" and carried["confidence"] == 0.7
    assert carried["readers"] == ["u-9"]
    assert carried["denied"] == ["u-3"]


def test_every_mirrored_column_is_carried_and_exists_on_the_row():
    carried = _carry_signals(_stub())
    missing = [c for c in MIRRORED if c not in carried]
    assert not missing, f"re-embed drops mirrored columns: {missing}"
    unknown = [c for c in MIRRORED if c not in EMBEDDING_PERSISTED_COLS]
    assert not unknown, f"not a memory_embeddings column: {unknown}"


def test_legacy_stub_without_the_columns_lands_the_defaults_not_a_crash():
    row = _stub()
    for c in ("source_class", "verified", "conflict_checked_at"):
        row.pop(c)
    carried = _carry_signals(row)
    assert carried["source_class"] == "" and carried["verified"] == 0
    assert carried["conflict_checked_at"] is None


def _function_body(fn_name: str) -> str:
    """The function's own source: nothing the module defines after it."""
    return inspect.getsource(getattr(sweeps, fn_name))


def _stub_select() -> str:
    """The select list of the stub read: the text before its FROM."""
    return _function_body("_stub_rows").split("FROM loom.memory_embeddings FINAL", 1)[0]


def test_stub_and_orphan_selects_read_the_columns_the_carry_needs():
    # find_embedding_stubs' FINAL read of the stubs it hands the worker
    stub_select = _stub_select()
    for col in (
        "source_class",
        "verified",
        "conflict_checked_at",
        "content_sha256",
        "readers",
        "denied",
    ):
        assert re.search(rf"\b{col}\b", stub_select), f"find_embedding_stubs omits {col}"
    assert "_stub_rows(" in _function_body("find_embedding_stubs")
    from server.memory.store.sweeps import _EMBEDDING_MIRROR_COLUMNS

    # the orphan repair and memory.reindex read loom.memory, which has no
    # verified column; the class and the attestation state must come across
    for fn in ("_orphan_heads", "_memories_to_reindex"):
        assert "_EMBEDDING_MIRROR_COLUMNS" in _function_body(fn), fn
    assert "m.readers" in _EMBEDDING_MIRROR_COLUMNS
    assert "m.denied" in _EMBEDDING_MIRROR_COLUMNS
    assert "m.source_class" in _EMBEDDING_MIRROR_COLUMNS
    assert "m.content_sha256" in _EMBEDDING_MIRROR_COLUMNS
    assert re.search(r"\) AS verified\b", _EMBEDDING_MIRROR_COLUMNS)


def test_the_mirror_names_every_column_both_tables_hold():
    """A column `loom.memory` and `loom.memory_embeddings` both hold has a source in the
    mapping, all but the two a caller sets itself, so the reads that select the mapping's
    columns select it. The restore statements take the source of each mirrored column
    from the mapping as their module is imported, which a server under the Postgres
    authority does as it starts (`test_restore_backlog.py`)."""
    from server.memory.store.rows import MEMORY_PERSISTED_COLS
    from server.memory.store.sweeps import _EMBEDDING_MIRROR_COLUMNS, EMBEDDING_MIRROR

    shared = {c for c in EMBEDDING_PERSISTED_COLS if c in MEMORY_PERSISTED_COLS}
    assert shared - set(EMBEDDING_MIRROR) == {"tombstoned_at", "version"}
    assert re.search(r"\bm\.readers\b", _EMBEDDING_MIRROR_COLUMNS)
    assert re.search(r"\bm\.denied\b", _EMBEDDING_MIRROR_COLUMNS)


def test_the_fill_carries_every_column_the_mirror_names():
    """The row the worker writes over a stub holds every column the stub mirrors from its
    memory, all but the excerpt, which the fill writes itself: a column the fill left out
    would read its default on the filled row."""
    from server.memory.store.sweeps import EMBEDDING_MIRROR

    assert set(EMBEDDING_MIRROR) - set(_carry_signals(_stub())) == {"content_excerpt"}
    stub_select = _stub_select()
    unread = [c for c in EMBEDDING_MIRROR if not re.search(rf"\b{c}\b", stub_select)]
    assert not unread, f"the stub read omits {unread}"


# A fence and a retirement hold no text and are served to nobody.
_UNSERVED = {
    ("server/memory/store/embeddings.py", "fence_vectors"),
    ("server/memory/store/pg_shared.py", "retired_vector"),
}


def _carries_labels(value: ast.expr) -> bool:
    return isinstance(value, ast.Call) and ast.unparse(value.func) == "label_scope.carried"


def test_every_builder_that_names_its_columns_names_the_reader_list():
    """A call that builds an embedding row column by column, spreading no row, names
    `readers` and `denied`. A call that spreads a row is not checked here."""
    found: set[tuple[str, str]] = set()
    missing: list[str] = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        source = path.read_text()
        if "build_embedding_row(" not in source:
            continue
        rel = path.relative_to(ROOT).as_posix()
        for fn in ast.walk(ast.parse(source)):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call):
                    continue
                if ast.unparse(call.func).rpartition(".")[2] != "build_embedding_row":
                    continue
                spreads = [k.value for k in call.keywords if k.arg is None]
                if not all(_carries_labels(v) for v in spreads):
                    continue
                found.add((rel, fn.name))
                named = {k.arg for k in call.keywords}
                if (rel, fn.name) in _UNSERVED:
                    continue
                if "readers" not in named or "denied" not in named:
                    missing.append(f"{rel}:{call.lineno} {fn.name}")
    assert not missing, f"an embedding row built without its memory's readers or denied: {missing}"
    assert found >= _UNSERVED, f"no longer a builder: {_UNSERVED - found}"

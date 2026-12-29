"""The copy rows a chunk batch takes (`server/knowledge/domain/vector_copy.py`), and the
copy table's place among the tables its rows' readers and removers name.

A defect these fail on: a copy row for a chunk with no vector, which the table's codec
refuses for the whole insert; a copy row under another org or namespace than its chunk's,
or with the chunk's label columns or hidden flag dropped, which a scan would serve past a
restricted reader or a hidden chunk; a row placed in a cluster or band nothing assigned;
a write column list that names the partition key; and a gate migration that is not the
table's.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from server.core import label_scope
from server.core.retention_stamps import STAMPED_TABLES
from server.knowledge.domain import vector_copy

ROOT = Path(__file__).resolve().parents[2]
WIDTH = 4
AT = datetime(2026, 1, 2, 3, 4, 5)


def _chunk(idx: int = 0, **over: Any) -> dict[str, Any]:
    row = {
        "org": "acme",
        "namespace": "docs",
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": "text",
        "doc_version": 7,
        "embedding_model": "m1",
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "agent": "writer",
        "user_id": "alice",
        "session_id": "s1",
        "embed_input_sha256": f"sha{idx}",
        "created_at": AT,
    }
    return {**row, **over}


def test_a_copy_row_is_its_chunks_key_identity_labels_and_vector() -> None:
    rows = [
        _chunk(0, label_set_id=9, reach_removed=["team#1:r"]),
        _chunk(1, namespace="other", org="globex", hidden=1, user_id="bob"),
    ]
    assert vector_copy.copy_rows(rows) == [
        {
            "org": "acme",
            "namespace": "docs",
            "embedding_model": "m1",
            "set_id": 0,
            "cid": 0,
            "band": 0,
            "source_uri": "doc://a",
            "chunk_idx": 0,
            "doc_version": 7,
            "hidden": 0,
            "agent": "writer",
            "user_id": "alice",
            "session_id": "s1",
            "label_set_id": 9,
            "reach_removed": ["team#1:r"],
            "embed_input_sha256": "sha0",
            "embedding": [0.5] * WIDTH,
            "created_at": AT,
        },
        {
            "org": "globex",
            "namespace": "other",
            "embedding_model": "m1",
            "set_id": 0,
            "cid": 0,
            "band": 0,
            "source_uri": "doc://a",
            "chunk_idx": 1,
            "doc_version": 7,
            "hidden": 1,
            "agent": "writer",
            "user_id": "bob",
            "session_id": "s1",
            "label_set_id": 0,
            "reach_removed": [],
            "embed_input_sha256": "sha1",
            "embedding": [0.5] * WIDTH,
            "created_at": AT,
        },
    ]


def test_a_chunk_without_a_whole_vector_takes_no_copy_row() -> None:
    """A stub carries no vector, and a vector shorter or longer than its width is not
    one the codec takes."""
    rows = [
        _chunk(0, embedding_dim=0, embedding=[]),
        _chunk(1, embedding_dim=0, embedding=[0.5] * WIDTH),
        _chunk(2, embedding=[0.5] * (WIDTH - 1)),
        _chunk(3, embedding=[0.5] * (WIDTH + 1)),
        _chunk(4),
    ]
    assert [r["chunk_idx"] for r in vector_copy.copy_rows(rows)] == [4]
    assert vector_copy.copy_rows([]) == []


def test_every_copy_row_holds_the_write_columns_and_never_the_partition_key() -> None:
    """The insert names its columns, so the table's default places each row's
    partition; the label columns are the dependent tables' own."""
    [row] = vector_copy.copy_rows([_chunk()])
    assert tuple(row) == vector_copy.COPY_COLUMNS
    assert "part_key" not in vector_copy.COPY_COLUMNS
    assert set(label_scope.DEPENDENT_COLUMNS) <= set(vector_copy.COPY_COLUMNS)


def test_the_vector_gate_names_its_migration() -> None:
    """A write that stores no chunk vector and the clear pass wait for the fleet at this
    constant, and the runner's check of the copies is keyed on the same file."""
    name = f"{vector_copy.VECTORS_IN_COPY_MIGRATION}_chunk_vectors_in_copy.sql"
    migration = ROOT / "schemas/migrations" / name
    assert migration.is_file()
    assert "VECTORS_IN_COPY_MIGRATION" in migration.read_text(encoding="utf-8")


def test_the_copy_is_a_dependent_stamped_table() -> None:
    """A read of the copy takes its rows without their head, so it carries the label
    columns; and its inserts carry the retention stamps its TTL reads."""
    assert "loom.chunk_ivf" in label_scope.DEPENDENT_TABLES
    assert "loom.chunk_ivf" in STAMPED_TABLES


def test_a_copy_row_takes_the_access_set_its_document_is_given() -> None:
    """An access mirror's row carries its document's set, by (org, namespace, address);
    a document the sets do not name, and every row with no sets, stays in set 0."""
    mirror = "acl-0123456789abcdef01234567"
    rows = [_chunk(0, namespace=mirror), _chunk(1, namespace=mirror, source_uri="doc://b")]
    sets = {("acme", mirror, "doc://a"): 42}
    assert [r["set_id"] for r in vector_copy.copy_rows(rows, sets=sets)] == [42, 0]
    assert [r["set_id"] for r in vector_copy.copy_rows(rows)] == [0, 0]


def test_a_shadows_copy_row_takes_its_chunks_label_set() -> None:
    """A derived shadow's row carries its own chunk's label set, so a reader's sets are
    key ranges of the copy; a plain namespace's labelled row stays in set 0."""
    rows = [
        _chunk(0, namespace="docs~derived", label_set_id=9),
        _chunk(1, namespace="docs~derived", label_set_id=11),
        _chunk(2, label_set_id=9),
    ]
    assert [r["set_id"] for r in vector_copy.copy_rows(rows)] == [9, 11, 0]


def test_the_shadow_gate_names_its_migration() -> None:
    """A shadow's fill, and a search that reads a filled shadow's copy, wait for the fleet
    at this constant: an older build writes a shadow's chunks with no copy row."""
    [migration] = (ROOT / "schemas/migrations").glob(f"{vector_copy.SHADOW_COPY_MIGRATION}_*.sql")
    assert migration.name.endswith("_shadow_chunks_in_copy.sql")
    assert "SHADOW_COPY_MIGRATION" in migration.read_text(encoding="utf-8")


def test_the_shadow_clusters_gate_names_its_migration() -> None:
    """A set of `ivf` on a shadow, and the build that clusters it, wait for the fleet at
    this constant: an older build's erasure leaves a shadow's centroids."""
    pattern = f"{vector_copy.SHADOW_CLUSTERS_MIGRATION}_*.sql"
    [migration] = (ROOT / "schemas/migrations").glob(pattern)
    assert migration.name.endswith("_shadow_clusters_gate.sql")
    assert "SHADOW_CLUSTERS_MIGRATION" in migration.read_text(encoding="utf-8")


def test_a_shadow_keeps_its_chunks_vectors_and_its_state_is_its_targets() -> None:
    """Every write copies a shadow's chunks, but the copy holds them all only once its
    fill ran, so its chunks keep their vectors and it keeps no copy row of its own."""
    assert not vector_copy.complete("docs~derived")
    assert not vector_copy.drops_vector("docs~derived")
    assert vector_copy.complete("docs") and vector_copy.drops_vector("docs")

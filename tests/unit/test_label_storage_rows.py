"""Where a labelled write's rows land and what they carry: a label that names a namespace
stores the memory version row, its search document and its chunks, and a document with its
chunks, under the target's derived shadow with every label column; a write with only
removals stays in the target with them; a document stored apart is judged by its target."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import ValidationError
from server.knowledge.api.models_anchors import DerivedFromIn
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import writes as knowledge_writes
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels
from server.memory.app.set_commit import _SetWrite
from server.memory.app.write import _set_build_memory_row
from server.memory.domain.labels import LabelSet
from server.memory.store import search_document_row

NOW = datetime(2026, 1, 2, 3, 4, 5)
LABELLED = LabelSet(("r1#0", "r2#3"), ("e1#0:everyone",), "bot", "agent", derived_from_run="X")
REMOVALS_ONLY = LabelSet((), ("e1#0:everyone",), "bot", "agent")
HEAD = tuple(label_scope.HEAD_COLUMNS)
DEPENDENT = tuple(label_scope.DEPENDENT_COLUMNS)


def _memory_row(label: LabelSet | None) -> dict[str, Any]:
    body = MemorySetInput(org="acme", namespace="c", agent="a", memory_key="k", value="the value")
    body._label = label
    w = _SetWrite(
        input=body,
        version=7,
        retyped_from="",
        existing=None,
        expires_at=None,
        serialized_value='"the value"',
    )
    _set_build_memory_row(w)
    assert w.stored_apart is (label is not None and bool(label.entries))
    return w.memory_row


def _columns(row: Any, columns: tuple[str, ...]) -> dict[str, Any]:
    return {c: row[c] for c in columns}


def test_a_labelled_memory_set_stores_its_rows_in_the_shadow() -> None:
    row = _memory_row(LABELLED)
    assert row["namespace"] == "c~derived"
    assert _columns(row, HEAD) == labels.label_columns(LABELLED)
    assert row["input_namespaces"] == ["r1#0", "r2#3"]
    assert row["derived_from_run"] == "X" and row["label_set_id"] == LABELLED.label_set_id
    document = search_document_row(
        row, embedding_model="m", embedding=[0.0, 1.0], key_embedding=[], key_text="", excerpt="e"
    )
    assert document["namespace"] == "c~derived"
    assert _columns(document, DEPENDENT) == _columns(row, DEPENDENT)


def test_a_write_whose_label_only_removes_stays_in_the_target_with_its_removals() -> None:
    row = _memory_row(REMOVALS_ONLY)
    assert row["namespace"] == "c"
    assert (row["label_set_id"], row["reach_removed"]) == (0, ["e1#0:everyone"])


def test_a_write_without_a_computed_label_is_stored_as_before() -> None:
    row = _memory_row(None)
    assert row["namespace"] == "c"
    assert _columns(row, HEAD) == label_scope.head_defaults()


def test_a_touch_or_tombstone_of_a_shadow_row_keeps_its_columns() -> None:
    from server.memory.store import build_memory_version_row
    from server.memory.store.rows import _hydrate

    stored = _hydrate({**_memory_row(LABELLED), "value": "the value", "tags": []})
    for change in ({"recall_count": 3}, {"tombstoned_at": NOW}):
        row = build_memory_version_row(stored, **change)
        assert row["namespace"] == "c~derived"
        assert _columns(row, HEAD) == labels.label_columns(LABELLED)


def test_a_labelled_document_and_its_chunks_carry_the_label() -> None:
    doc = documents_repo.build_document_row(
        prior=None,
        org="acme",
        namespace="c~derived",
        source_uri="a.md",
        content="text",
        version=1,
        **labels.label_columns(LABELLED),
    )
    assert _columns(doc, HEAD) == labels.label_columns(LABELLED)
    (chunk,) = chunks_repo.build_chunk_rows(
        org="acme",
        namespace="c~derived",
        source_uri="a.md",
        title="T",
        chunks=[Chunk(idx=0, text="text")],
        contexts=[""],
        embeddings=[[0.0, 1.0]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=2,
        now=NOW,
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": ""},
        head=doc,
    )
    assert chunk["namespace"] == "c~derived"
    assert _columns(chunk, DEPENDENT) == _columns(doc, DEPENDENT)


def test_a_labelled_upsert_is_addressed_to_the_shadow_and_its_sources_to_the_target() -> None:
    body = KnowledgeUpsertInput(
        org="acme",
        namespace="c",
        source_uri="a.md",
        content="text",
        derived_from=[
            DerivedFromIn(source_uri="b.md", revision=1),
            DerivedFromIn(namespace="r1", source_uri="x", revision=2),
        ],
    )
    apart = knowledge_writes._apart(body, LABELLED)
    assert apart.namespace == "c~derived"
    assert [(s.namespace, s.source_uri) for s in apart.derived_from or ()] == [
        ("c", "b.md"),
        ("r1", "x"),
    ]
    with pytest.raises(ValidationError):
        knowledge_writes._apart(body.model_copy(update={"replaces": ["old.md"]}), LABELLED)


def test_a_document_in_a_shadow_is_admitted_by_its_targets_suites() -> None:
    admission = DocumentAdmission("acme", "c", passed=frozenset({("a.md", "h")}))
    row = {"org": "acme", "namespace": "c~derived", "source_uri": "a.md", "content_sha256": "h"}
    assert admission.admits(row)
    assert not admission.admits({**row, "namespace": "d~derived"})

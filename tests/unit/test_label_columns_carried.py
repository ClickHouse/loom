"""Every rewrite carries the label columns from the row it replaces, and a new key takes the
defaults (docs/architecture/labels.md, "Every rewrite carries them"). No build writes a
label yet; these rows stand for one a later build wrote."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core import label_scope
from server.knowledge.app import reports as reports_app
from server.knowledge.domain import reports as report_rules
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory import store as mr
from server.memory.app import snapshot_rows
from server.memory.store import pg_memory, record_rewrites, records, session_briefs
from server.memory.store.rows import memory_head_state
from tests.unit.memory_rows import memory_head

LABEL = {
    "input_namespaces": ["finance#7", "user:alice"],
    "label_set_id": 2**63 + 5,
    "reach_removed": ["hr#3:declassified"],
    "derived_from_run": "run-1",
}
DEPENDENT = {"label_set_id": LABEL["label_set_id"], "reach_removed": LABEL["reach_removed"]}
NOW = datetime(2031, 5, 7, 12, 0, 0)


def _labels(row: Any, columns: Any = label_scope.HEAD_COLUMNS) -> dict[str, Any]:
    return label_scope.carried(row, columns)


# --- memory --------------------------------------------------------------------------


def test_a_memory_version_carries_the_label_of_the_row_it_replaces() -> None:
    head = memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    assert _labels(head) == LABEL
    assert _labels(mr.build_memory_version_row(head, tombstoned_at=NOW)) == LABEL
    revised = mr.build_revision_row(head, {"value": "w", "memory_type": "fact"})
    assert _labels(revised) == LABEL


def test_a_first_version_takes_the_defaults() -> None:
    row = mr.build_first_version_row({"memory_key": "k", "value": "v"}, now=NOW)
    assert _labels(row) == label_scope.head_defaults()


def test_an_embedding_takes_its_memory_rows_dependent_columns() -> None:
    head = memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    assert _labels(head, label_scope.DEPENDENT_COLUMNS) == DEPENDENT
    row = mr.build_embedding_row(**_labels(head, label_scope.DEPENDENT_COLUMNS))
    assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    assert {c: mr.build_embedding_row()[c] for c in DEPENDENT} == {
        "label_set_id": 0,
        "reach_removed": [],
    }


def test_a_postgres_head_keeps_the_label_and_a_row_without_one_reads_the_defaults() -> None:
    row = mr.build_memory_version_row(
        memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    )
    assert _labels(pg_memory.decode_row(pg_memory.encode_row(row))) == LABEL
    plain = mr.build_first_version_row({"memory_key": "k", "value": "v"}, now=NOW)
    encoded = pg_memory.sparse_row(pg_memory.encode_row(plain))
    assert not set(label_scope.HEAD_COLUMNS) & set(encoded)  # a default is not stored
    assert _labels(pg_memory.decode_row(encoded)) == label_scope.head_defaults()


def test_the_label_is_outside_the_head_state_and_travels_in_a_snapshot_as_its_entries() -> None:
    labelled = memory_head(org="o", namespace="n", memory_key="k", value="v", **LABEL)
    plain = labelled.model_copy(update=label_scope.head_defaults())
    assert memory_head_state(labelled) == memory_head_state(plain)
    carried = set(label_scope.HEAD_COLUMNS) & set(snapshot_rows.SNAPSHOT_COLUMNS)
    assert carried == {"input_namespaces", "reach_removed"}


# --- documents and chunks ------------------------------------------------------------


def _doc(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "source_uri": "doc-a",
        "doc_id": "11111111-1111-1111-1111-111111111111",
        "title": "Title",
        "content": "body",
        "version": 1,
        "ingested_at": NOW,
        **LABEL,
    }
    base.update(over)
    return DocumentRow(**base)


def test_a_document_version_keeps_the_label_through_new_text() -> None:
    doc = _doc()
    assert _labels(documents_repo.build_document_row(doc, version=2)) == LABEL
    rewritten = documents_repo.build_document_row(
        prior=doc, org="o", namespace="n", source_uri="doc-a", content="new", version=2
    )
    assert _labels(rewritten) == LABEL
    first = documents_repo.build_document_row(
        prior=None, org="o", namespace="n", source_uri="doc-b", content="c", version=1
    )
    assert _labels(first) == label_scope.head_defaults()


def _chunks(head: Any) -> list[dict[str, Any]]:
    from server.knowledge.domain.chunking import Chunk

    rows = chunks_repo.build_chunk_rows(
        org="o",
        namespace="n",
        source_uri="doc-a",
        title="Title",
        chunks=[Chunk(idx=0, text="body")],
        contexts=[""],
        embeddings=[[0.0, 1.0]],
        tags=[],
        metadata="{}",
        doc_version=2,
        revision=1,
        doc_format="",
        embedding_model="m",
        embedding_dim=2,
        now=NOW,
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": ""},
        head=head,
    )
    return [dict(r) for r in rows]


def test_a_chunk_takes_the_dependent_columns_of_the_document_it_is_cut_from() -> None:
    (row,) = _chunks(_doc())
    assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    (plain,) = _chunks(None)
    assert {c: plain[c] for c in DEPENDENT} == label_scope.dependent_defaults()


# --- records, briefs and reports ------------------------------------------------------


def test_a_record_close_and_restamp_copy_the_label() -> None:
    for sql in (records._COPY_ACTIVE_RECORDS, record_rewrites._RESTAMP):
        into, select = sql.split("SELECT", 1)
        for column in label_scope.HEAD_COLUMNS:
            assert column in into and column in select.split("FROM", 1)[0], column


def test_a_brief_save_keeps_the_label_and_a_new_brief_has_none() -> None:
    prev = session_briefs.build_brief_row(None, org="o", namespace="n", brief_key="b")
    assert _labels(prev) == label_scope.head_defaults()
    labelled = {**prev, **LABEL}
    nxt = session_briefs.build_brief_row(labelled, goal="g")
    assert _labels(nxt) == LABEL


def test_a_report_version_carries_the_label_in_clickhouse() -> None:
    blank = reports_app.blank_version("o", "n", "ann")
    assert _labels(blank) == label_scope.head_defaults()
    assert set(label_scope.HEAD_COLUMNS) <= set(report_rules.COLUMNS)
    assert not set(label_scope.HEAD_COLUMNS) & set(report_rules.PG_COLUMNS)


# --- rows derived from an item ---------------------------------------------------------


def test_a_link_and_a_derivation_record_copy_their_owner_heads_label() -> None:
    from server.knowledge.domain.item_links import (
        Authority,
        Basis,
        DerivationCounts,
        ItemRef,
        LinkAssertion,
        Writer,
    )
    from server.knowledge.store import item_links

    removed = tuple(DEPENDENT["reach_removed"])
    owner = ItemRef(
        "o", "n", "kb://docs/a.md", 3, label_set_id=DEPENDENT["label_set_id"], reach_removed=removed
    )
    writer = Writer(actor="process:sync", source_class="derived")
    link = LinkAssertion(
        relation="cites",
        from_address="kb://docs/a.md",
        to_address="kb://docs/b.md",
        basis=Basis.DECLARED,
        authority=Authority.STRONG,
        asserter="field:owner",
    )
    record = item_links.derivation_row(
        owner,
        writer,
        content_sha256="0" * 64,
        profile_version=1,
        profile_digest="",
        state="current",
        counts=DerivationCounts(),
        version=1,
    )
    for row in (item_links.link_row(owner, link, writer, asserted_at=NOW, version=1), record):
        assert {c: row[c] for c in DEPENDENT} == DEPENDENT
    plain = item_links.link_row(
        ItemRef("o", "n", "kb://docs/a.md", 3), link, writer, asserted_at=NOW, version=1
    )
    assert {c: plain[c] for c in DEPENDENT} == label_scope.dependent_defaults()


def test_the_link_ends_view_carries_the_label_columns_to_each_end() -> None:
    from tests.unit.schema_ddl import ddl

    view = ddl("item_link_ends_mv")
    select = view.split("AS SELECT", 1)[1]
    for column in label_scope.DEPENDENT_COLUMNS:
        assert f"    {column}" in select, column


def test_the_facet_row_holds_the_label_columns() -> None:
    from server.knowledge.store import document_facets

    assert set(label_scope.DEPENDENT_COLUMNS) <= set(document_facets.COLUMNS)

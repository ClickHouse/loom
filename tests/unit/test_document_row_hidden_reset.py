"""`build_document_row` keeps a row's hidden spans only with the text they were cut
over (HD7): a row built from `existing` with other text and no spans of its own stores
none; the same text carries them; a write that names its own spans stores those."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.knowledge.domain.hidden_text import Part, join_parts, spans_json
from server.knowledge.store.documents import DocumentRow, build_document_row

RENDERED = join_parts([Part("Visible."), Part("Hidden.", "vanish", "paragraph 2")])
SPANS = spans_json(RENDERED.spans, checked=True)


def _existing(**over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "docs/guide.docx",
        "doc_id": "00000000-0000-0000-0000-000000000001",
        "title": "Guide",
        "content": RENDERED.content,
        "version": 7,
        "revision": 2,
        "ingested_at": datetime(2026, 9, 19, tzinfo=UTC),
        "hidden_checked": 1,
        "hidden_json": SPANS,
    }
    return DocumentRow(**{**base, **over})


def test_the_same_text_carries_its_spans() -> None:
    row = build_document_row(_existing(), version=8, tags=["moved"])
    assert (row["hidden_json"], row["hidden_checked"]) == (SPANS, 1)


def test_other_text_drops_the_spans_of_the_text_it_replaces() -> None:
    row = build_document_row(_existing(), version=8, content="Rewritten text.")
    assert (row["hidden_json"], row["hidden_checked"]) == ("", 0)


def test_other_text_with_its_own_spans_stores_those() -> None:
    other = join_parts([Part("New."), Part("Other hidden.", "low_contrast")])
    own = spans_json(other.spans, checked=True)
    row = build_document_row(
        _existing(), version=8, content=other.content, hidden_json=own, hidden_checked=1
    )
    assert (row["hidden_json"], row["hidden_checked"]) == (own, 1)


def test_a_text_write_over_a_prior_row_stores_only_the_spans_it_names() -> None:
    fresh = build_document_row(
        prior=_existing(),
        org="acme",
        namespace="team",
        source_uri="docs/guide.docx",
        content=RENDERED.content,
        version=8,
    )
    assert (fresh["hidden_json"], fresh["hidden_checked"]) == ("", 0)
    named = build_document_row(
        prior=_existing(),
        org="acme",
        namespace="team",
        source_uri="docs/guide.docx",
        content=RENDERED.content,
        version=8,
        hidden_json=SPANS,
        hidden_checked=1,
    )
    assert (named["hidden_json"], named["hidden_checked"]) == (SPANS, 1)


def test_a_tombstone_of_the_row_carries_its_spans_with_its_text() -> None:
    row = build_document_row(_existing(), version=8, superseded_at=datetime(2026, 9, 20))
    assert row["hidden_json"] == SPANS

"""Every output field that serves tags is placed: how a field of a memory row's tags
keeps the people tags of a `high` decision (`decision:owner:<key>`, `decision:maker:<key>`)
to the reads that serve its value, or that the tags are not a memory row's.

A read that serves a `high` row without its value serves none of its people tags
(`decision_schema.without_people_tags`). A new output model with a `tags` field fails
here until it is placed: pass a `high` row's tags through the helper where the model is
built, or say why no `high` row's people tag reaches the field. `insights.query` and the
SQL surface serve rows of no typed model, so the tables a report reads and the views a
SQL user reads are placed by their `tags` column."""

from __future__ import annotations

import typing

from pydantic import BaseModel

from server.insights.domain import analysis, sql_surface
from server.operations.registry import ALL_OPERATIONS
from tests.unit import schema_ddl

_STRIPPED = "a `high` row's tags pass `without_people_tags` where the model is built"
_COUNTED = "counted over `TAGS_WITHOUT_VALUE_SQL`, a `high` row's tags without its people tags"
_AUDITED = "the read serves the row's value and audits a `high` one"
_NO_HIGH_ROW = "the read's statements serve no `high` row"

# Model.field -> how the tags of a memory row are served there.
MEMORY_ROW_TAGS: dict[str, str] = {
    "_MemoryListEntry.tags": _STRIPPED,
    "MemoryProposal.tags": _STRIPPED,
    "MemoryProposal.kept_tags": _STRIPPED,
    "ReplacedMemory.kept_tags": "empty for a `high` row, which is never revised",
    "_MemoryHistoryRow.tags": (
        "a version of a key with a `high` version passes the helper when the row is served "
        "without its text; one served with its text is audited"
    ),
    "InspectView.top_tags": _COUNTED,
    "NamespaceTaxonomyOutput.tags": _COUNTED,
    "MemoryGetOutput.tags": _AUDITED,
    "MemoryGetOutput.kept_tags": _AUDITED,
    "_SnapshotMemoryRow.tags": _AUDITED,
    "_SnapshotLabelledRow.tags": _AUDITED,
    "_MemorySearchHit.tags": _NO_HIGH_ROW,
    "_MemoryForFileHit.tags": _NO_HIGH_ROW,
    "ObserveRecordOutput.tags": "the tags of the observation the call wrote",
    "_ProcedureMatch.tags": "a procedure's own tags, in its body, which no list reads of a `high` row",
    "_ProcedureSummary.tags": "a procedure's own tags, in its body, which no list reads of a `high` row",
}
# Fields that serve the tags of a document, a source's card or a namespace: no memory row.
OTHER_TAGS = frozenset(
    {
        "AssistantCitation.tags",
        "CardExample.tags",
        "CatalogCard.tags",
        "CatalogItem.tags",
        "CitationDocSet.tags",
        "FetchItemOut.tags",
        "KnowledgeGetOutput.tags",
        "KnowledgeSourceKindOptions.author_tags",
        "KnowledgeUpdateMetadataOutput.tags",
        "LiveOperationCard.tags",
        "NamespaceGetOutput.tags",
        "SourceCardSummary.item_tags",
        "SourceCardSummary.tags",
        "_KnowledgeListEntry.tags",
        "_NamespaceEntry.tags",
        "_SearchHit.tags",
    }
)
# Table of the `insights.query` catalog with a `tags` column -> how a report reads it.
REPORT_TAGS: dict[str, str] = {
    "memory": "read as `TAGS_WITHOUT_VALUE_SQL` wherever a report names the column",
    "documents": "a document's tags: no memory row",
}
# View of the SQL surface with a `tags` column -> how it selects a memory row's tags.
VIEW_TAGS: dict[str, str] = {
    "sql_v1_memories": (
        "a row served without its value is selected as `TAGS_WITHOUT_VALUE_SQL`, less the "
        "tags about its text (a set-aside note and the two labels a write sets from the "
        "text); the view serves no `high` value"
    ),
    "sql_v1_memory_history": (
        "a version served without its value is selected as `TAGS_WITHOUT_VALUE_SQL` under "
        "the view's own test of a key with a `high` version, whose every version it serves "
        "without its value, less the tags about its text"
    ),
}


def _tag_fields(annotation: object, seen: frozenset[type]) -> set[str]:
    """`Model.field` for each field named `tags` or `<word>_tags` of the models that
    `annotation` reaches."""
    if typing.get_origin(annotation) is not None:
        return {f for arg in typing.get_args(annotation) for f in _tag_fields(arg, seen)}
    if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
        return set()
    if annotation in seen:
        return set()
    found: set[str] = set()
    for name, field in annotation.model_fields.items():
        if name == "tags" or name.endswith("_tags"):
            found.add(f"{annotation.__name__}.{name}")
        found |= _tag_fields(field.annotation, seen | {annotation})
    return found


def test_every_output_field_that_serves_tags_is_placed() -> None:
    served = {f for op in ALL_OPERATIONS for f in _tag_fields(op.output_model, frozenset())}
    placed = set(MEMORY_ROW_TAGS) | OTHER_TAGS
    assert served - placed == set(), "an output field of tags with no place in this census"
    assert placed - served == set(), "a census row for a field no op serves"
    assert not set(MEMORY_ROW_TAGS) & OTHER_TAGS


def test_every_report_table_with_tags_is_placed() -> None:
    with_tags = {t.name for t in analysis.TABLES if any(c.name == "tags" for c in t.columns)}
    assert with_tags == set(REPORT_TAGS), "a report table of tags with no place in this census"


def test_every_sql_surface_view_with_tags_is_placed() -> None:
    with_tags = {v for v in sql_surface.VIEWS if "tags" in schema_ddl.columns(v)}
    assert with_tags == set(VIEW_TAGS), "a SQL surface view of tags with no place in this census"

"""Every input field that takes a tag is placed: what a call that names a people tag of
a decision there (`decision:owner:<key>`, `decision:maker:<key>`) does with a `high`
memory.

A call placed here that serves no value of a `high` decision selects, counts, lists or
marks no `high` row by a people tag. A new input field that takes a tag fails here until
it is placed: gate the statement that applies it (`decision_filters.names_people` or
`keeps_high`, the statement's term and the withheld store figures), or say why no `high`
memory can match it. The twin of this census for output fields is
`test_served_tags_census.py`, which also places the `tags` column an `insights.query`
report or a SQL user filters on. The assistant's tools are these ops, called over the MCP
transport with the same input models.

An op that takes the person filters (`owner`, `decision_maker`), which select by the
people tags of the person's keys, is placed too, with the function that withholds the
store figures of a call that sends one."""

from __future__ import annotations

import importlib
import inspect
import typing
from typing import NamedTuple

from pydantic import BaseModel

from server.memory.api.models_decision_filters import DecisionFilterFields
from server.memory.domain import decision_filters
from server.memory.domain.memory_types import is_embedded
from server.operations.registry import ALL_OPERATIONS


class Gate(NamedTuple):
    """How a call that names a people tag keeps `high` memories out: `gate` is the
    `module:name` that tests the call's tags with that name of `decision_filters`, `term`
    what keeps a `high` row out of the rows the tags select, and `withheld` the
    `module:function` whose own body withholds the answer's store figures, '' for a call
    that runs no statement for its caller."""

    gate: str
    term: str
    withheld: str


_NOT_HIGH = "the statement adds `not_high_sql()`"
_APPLY = Gate("server.memory.app.apply:names_people", _NOT_HIGH, "server.memory.app.apply:resolve")
_COPY_RULE = Gate(
    "server.memory.domain.copy_rules:names_people",
    f"{_NOT_HIGH}, and a row read again is judged the same way (`copy_rules.matches`)",
    "server.memory.app.copy_rules:_evaluate",
)
_SEARCH = Gate(
    "server.memory.app.search.tiers:keeps_high",
    "a tier is read with `exclude_high_sensitivity`, and every leg reads the search copy, "
    "which holds no `high` row",
    "server.memory.app.search.tiers:_prepend_tier",
)
# Model.field -> the gate a call that names a people tag there passes.
GATED: dict[str, Gate] = {
    "ApplyFilter.tags_all": _APPLY,
    "ApplyFilter.tags_any": _APPLY,
    "CopyRuleConditions.tags_all": _COPY_RULE,
    "CopyRuleConditions.tags_any": _COPY_RULE,
    "DeclassifyFilter.tags": Gate(
        "server.memory.app.declassify:names_people",
        "the selection of `loom.memory` adds `not_high_sql()`, and that of the memory "
        "heads Postgres holds its twin; no other table it reads holds a decision",
        "server.memory.app.declassify:handle_governance_declassify",
    ),
    "MemoryAskInput.tags": Gate(
        "server.memory.app.ask.completion:keeps_high",
        "the read by key keeps no `high` row, and every leg reads the search copy, which "
        "holds none",
        "server.memory.app.ask.completion:bridge_rows_by_key",
    ),
    "MemoryForFileInput.tags": Gate(
        "server.memory.app.for_file:names_people",
        "the statement keeps no `high` row under any tags (`FILE_LISTING_VISIBLE`)",
        "server.memory.app.for_file:handle_memory_for_file",
    ),
    "MemoryListInput.tags": Gate(
        "server.memory.app.query:keeps_high",
        "the statements add `people_tag_where`, and a list at another time names no key "
        "that is `high` in any version",
        "server.memory.app.query:handle_memory_list",
    ),
    "MemoryProposalsInput.tags": Gate(
        "server.memory.app.proposals_ops:names_people",
        _NOT_HIGH,
        "server.memory.app.proposals_ops:_read_proposals",
    ),
    "MemorySearchInput.exclude_tags": _SEARCH,
    "MemorySearchInput.tags": _SEARCH,
    "TaggedEvents.require_tag": Gate(
        "server.memory.app.webhooks:names_people",
        "`Subscription.accepts` takes a change only when it states a sensitivity other than `high`",
        "",
    ),
}
# Model.field -> the placed field of another op's input the handler passes the tags on as.
PASSED_ON: dict[str, str] = {
    "MemoryBriefInput.tags": "MemoryAskInput.tags",
    "MemoryDemonstrateInput.example_tag": "MemorySearchInput.tags",
    "ProcedureMatchInput.tags": "MemorySearchInput.tags",
    # And to `knowledge.search`, which reads documents.
    "SearchInput.exclude_tags": "MemorySearchInput.exclude_tags",
    "SearchInput.tags": "MemorySearchInput.tags",
}
_SEARCH_COPY = "read from the search copy, which holds no `high` row"
# Model.field -> the source the tags are matched in, which holds no `high` memory, or
# none with a people tag.
NO_HIGH_ROW: dict[str, str] = {
    "MemorySearchInput.demote_tags": f"ranks the rows a leg {_SEARCH_COPY}",
    "MemorySearchTraceInput.demote_tags": f"ranks the rows the vector leg {_SEARCH_COPY}",
    "MemorySearchTraceInput.exclude_tags": f"the vector leg alone, {_SEARCH_COPY}",
    "MemorySearchTraceInput.tags": f"the vector leg alone, {_SEARCH_COPY}",
    "MemoryTimelineInput.tags": _SEARCH_COPY,
    "ProcedureListInput.tags": (
        "judged in process on the tags `memory.list` served, a `high` row's without its people tags"
    ),
}
# Fields whose tags the call stores on the rows it writes: it selects no row by them.
WRITTEN = frozenset(
    {
        "ApplyLabel.tags",
        "DecisionRecordInput.tags",
        "ExperimentRecordInput.tags",
        "HypothesisRecordInput.tags",
        "MemoryImportCuratedInput.extra_tags",
        "MemoryMoveInput.tags",
        "MemorySetFromMessagesInput.extra_tags",
        "MemorySetInput.tags",
        "MemoryUpdateByIdInput.tags",
        "MemoryUpdateInput.tags",
        "ObserveRecordInput.tags",
        "ProcedureAddInput.tags",
        "RequirementRecordInput.tags",
        "_BulkSetEntry.tags",
        "_MemoryImportEntry.tags",
        "_SnapshotLabelledRow.tags",
        "_SnapshotMemoryRow.tags",
    }
)
_DOCUMENT = "a document's tags: a document is no decision and holds no sensitivity class"
_SOURCE = "the tags a source gives its documents"
_NAMESPACE = "a namespace's own tags"
# Model.field -> whose tags they are, where they are no memory row's.
NOT_MEMORY_ROWS: dict[str, str] = {
    "CardExample.tags": "an example on a source's card",
    "CodeRepoSetDocumentsInput.tags": _SOURCE,
    "DocSetSpec.tags": _DOCUMENT,
    "KnowledgeAddInput.tags": _DOCUMENT,
    "KnowledgeIngestInput.tags": _DOCUMENT,
    "KnowledgeListInput.tags": _DOCUMENT,
    "KnowledgeListInput.tags_none": _DOCUMENT,
    "KnowledgeSearchInput.exclude_tags": _DOCUMENT,
    "KnowledgeSearchInput.tags": _DOCUMENT,
    "KnowledgeSourceAddInput.item_tags": _SOURCE,
    "KnowledgeSourceAddInput.tags": _SOURCE,
    "KnowledgeSourceUpdateInput.item_tags": _SOURCE,
    "KnowledgeSourceUpdateInput.tags": _SOURCE,
    "KnowledgeSourceWorkerBatchEntry.tags": _DOCUMENT,
    "KnowledgeSourceWorkerPutInput.tags": _DOCUMENT,
    "KnowledgeUpdateMetadataInput.tags": _DOCUMENT,
    "KnowledgeUpsertInput.tags": _DOCUMENT,
    "NamespaceListInput.tags": _NAMESPACE,
    "NamespaceRegisterInput.tags": _NAMESPACE,
    "_KnowledgeBulkEntry.tags": _DOCUMENT,
}


# Input model -> the `module:function` that tests a call for a person filter
# (`server.memory.app.decision_filters.names_person`) and withholds its store figures.
PERSON_FILTERED: dict[str, str] = {
    "DecisionPrecedentsInput": "server.memory.app.decision:handle_decision_precedents",
    "MemoryListInput": "server.memory.app.query:handle_memory_list",
}


def _takes_text(annotation: object) -> bool:
    """Whether a value of `annotation` holds text: `str`, or a list, a mapping, a union or
    an annotated form of it. A flag or a number about tags (`tags_every`, `tag_boost`)
    holds none."""
    return annotation is str or any(_takes_text(arg) for arg in typing.get_args(annotation))


def _tag_fields(annotation: object, seen: frozenset[type]) -> set[str]:
    """`Model.field` for each field of the models `annotation` reaches whose name holds
    the word `tag` or `tags` and whose value holds text."""
    if typing.get_origin(annotation) is not None:
        return {f for arg in typing.get_args(annotation) for f in _tag_fields(arg, seen)}
    if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
        return set()
    if annotation in seen:
        return set()
    found: set[str] = set()
    for name, field in annotation.model_fields.items():
        if {"tag", "tags"} & set(name.split("_")) and _takes_text(field.annotation):
            found.add(f"{annotation.__name__}.{name}")
        found |= _tag_fields(field.annotation, seen | {annotation})
    return found


def test_every_input_field_that_takes_a_tag_is_placed() -> None:
    taken = {f for op in ALL_OPERATIONS for f in _tag_fields(op.input_model, frozenset())}
    tables: list[set[str]] = [
        set(GATED),
        set(PASSED_ON),
        set(NO_HIGH_ROW),
        set(WRITTEN),
        set(NOT_MEMORY_ROWS),
    ]
    placed = set().union(*tables)
    assert taken - placed == set(), "an input field of tags with no place in this census"
    assert placed - taken == set(), "a census row for a field no op takes"
    assert sum(map(len, tables)) == len(placed), "a field placed in two tables"


def test_a_gated_field_is_judged_and_withheld_where_the_census_says() -> None:
    """Fails when the module a row names no longer holds the gate of `decision_filters`
    under the row's name, or when the source of the function a row names no longer calls
    `withhold_store_parts()`: a call elsewhere in its module does not count. The per-op
    cases of each gated field drive the gate itself."""
    for field, placed in GATED.items():
        module, name = placed.gate.split(":")
        gate = getattr(importlib.import_module(module), name, None)
        assert gate is not None and gate is getattr(decision_filters, name), field
        if placed.withheld:
            module, name = placed.withheld.split(":")
            body = inspect.getsource(getattr(importlib.import_module(module), name))
            assert "withhold_store_parts()" in body, field


def test_an_op_that_takes_a_person_filter_withholds_its_store_figures() -> None:
    """Fails when an op whose input takes the person filters has no row, or when the
    source of the function a row names no longer holds `names_person(input)` and
    `withhold_store_parts()`. The per-op cases drive each handler under a person
    filter."""
    taking = {
        op.input_model.__name__
        for op in ALL_OPERATIONS
        if issubclass(op.input_model, DecisionFilterFields)
    }
    assert taking == set(PERSON_FILTERED)
    for model, placed in PERSON_FILTERED.items():
        module, name = placed.split(":")
        body = inspect.getsource(getattr(importlib.import_module(module), name))
        assert "names_person(input)" in body and "withhold_store_parts()" in body, model


def test_tags_passed_on_reach_a_field_that_keeps_high_rows_out() -> None:
    assert set(PASSED_ON.values()) <= set(GATED) | set(NO_HIGH_ROW)


def test_the_search_copy_holds_no_high_row() -> None:
    """The reason the fields matched in the search copy are placed by: a `high` row is
    given no row there."""
    assert is_embedded("decision", "") and not is_embedded("decision", "high")

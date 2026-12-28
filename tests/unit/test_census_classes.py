"""server/operations/content.py `CENSUS`: every op that answers content has a census
class, which decides the per-item content a call is served, and its input takes
`include_per_item` unless it renders a block; each op of `PER_ITEM_ENTRY` answers the
field's entry, and no other op does."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.core import per_item_scope
from server.core.per_item_scope import FIELD, CensusClass, Items, RequestFacts, Rows, resolve
from server.operations import per_item_census
from server.operations.content import CENSUS, PER_ITEM_ENTRY
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.transport import gates


def test_every_op_that_answers_content_has_a_class() -> None:
    assert per_item_census.unclassified() == []


def test_the_census_names_registered_ops_only() -> None:
    assert sorted(set(CENSUS) - set(OPERATIONS_BY_NAME)) == []


def test_the_named_classes() -> None:
    by_class = {cls: sorted(n for n, c in CENSUS.items() if c is cls) for cls in CensusClass}
    assert by_class[CensusClass.BULK] == [
        "memory.bulk_get",
        "memory.export_evidence",
        "memory.keys",
        "memory.list",
        "namespace.snapshot",
    ]
    assert by_class[CensusClass.RECALL] == ["context.pack", "memory.for_file", "session.brief_get"]
    assert by_class[CensusClass.RENDERED] == ["decision.pr_block", "memory.instructions_plan"]
    assert {
        "decision.precedents",
        "erasure.export",
        "memory.changes",
        "memory.digests",
        "memory.history",
        "profile.render",
        "task.counts",
    } <= set(by_class[CensusClass.READ])


@pytest.mark.parametrize(
    ("name", "items", "rows", "counts"),
    [
        ("memory.list", Items.NONE, Rows.OWN, True),
        ("context.pack", Items.NONE, Rows.NONE, True),
        ("knowledge.search", Items.ADMITTED, Rows.ADMITTED, False),
        ("decision.pr_block", Items.NONE, Rows.NONE, False),
        # No class, no content: what it reads to check a write's target it reads as a read.
        ("memory.delete", Items.ADMITTED, Rows.ADMITTED, False),
    ],
)
def test_an_ops_class_decides_what_a_call_that_does_not_ask_is_served(
    name: str, items: Items, rows: Rows, counts: bool
) -> None:
    """An MCP call that sends no `include_per_item` resolves from its op's class alone."""
    op = OPERATIONS_BY_NAME[name]
    scope = resolve(op.census_class, None, RequestFacts(op=name, transport="mcp"))
    assert (scope.items, scope.rows, scope.counts) == (items, rows, counts)


def test_the_field_is_on_every_classified_input_but_a_rendered_ones() -> None:
    takes = {
        op.name
        for op in ALL_OPERATIONS
        if op.input_model is not None and FIELD in op.input_model.model_fields
    }
    wanted = {name for name, cls in CENSUS.items() if cls is not CensusClass.RENDERED}
    assert sorted(takes - wanted) == [] and sorted(wanted - takes) == []


def test_the_field_lists_after_each_ops_own_in_its_schema() -> None:
    """The SDKs list an input's fields in its schema's order, the op's own first."""
    for op in ALL_OPERATIONS:
        if op.input_model is not None and FIELD in op.input_model.model_fields:
            assert list(op.input_model.model_json_schema()["properties"])[-1] == FIELD, op.name


@pytest.mark.parametrize("name", sorted(PER_ITEM_ENTRY))
def test_each_op_declared_to_carry_the_per_item_count_answers_its_entry(name: str) -> None:
    """Fails when an op of `PER_ITEM_ENTRY`, for which a label scope checks items to count
    what a request leaves out, answers no `include_per_item` entry: its input does not
    take the field, so no call of it counts, or its answer has no `applied` list the
    transport adds the entry to (`gates._with_per_item_entry`), so the count is checked
    and dropped."""
    op = OPERATIONS_BY_NAME[name]
    assert FIELD in op.input_model.model_fields
    gates.per_item(op, None, SimpleNamespace(include_per_item=False), transport="http")
    try:
        assert per_item_scope.current().counts and per_item_scope.answers_entry()
        per_item_scope.note_left_out()
        answer = gates._with_per_item_entry(op.output_model.model_construct(applied=[]))
    finally:
        per_item_scope.clear()
    assert [a.field for a in answer.applied] == [FIELD]


# The ops outside `PER_ITEM_ENTRY` whose input takes the field and whose answer has an
# `applied` the entry could ride in.
_COUNTING_NOTHING = sorted(
    op.name
    for op in ALL_OPERATIONS
    if op.name not in PER_ITEM_ENTRY
    and op.input_model is not None
    and FIELD in op.input_model.model_fields
    and "applied" in op.output_model.model_fields
)


@pytest.mark.parametrize("name", _COUNTING_NOTHING)
def test_an_op_not_declared_to_carry_the_per_item_count_never_answers_its_entry(
    name: str,
) -> None:
    """Fails when an op outside `PER_ITEM_ENTRY`, whose label scopes check no item to count
    what a request leaves out, answers an `include_per_item` entry once a read of the
    request counted (a search it runs inside): the number would leave those documents out,
    and an MCP reply measured as sent (`mcp_outcome.reply_adds`) would not hold it."""
    op = OPERATIONS_BY_NAME[name]
    gates.per_item(op, None, SimpleNamespace(include_per_item=False), transport="http")
    try:
        assert per_item_scope.current().counts and not per_item_scope.answers_entry()
        per_item_scope.note_left_out()
        answer = op.output_model.model_construct(applied=[])
        assert gates._with_per_item_entry(answer) is answer
        assert gates._with_per_item_entry({"found": True}) == {"found": True}
    finally:
        per_item_scope.clear()

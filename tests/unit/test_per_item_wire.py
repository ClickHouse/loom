"""The ops that carry a write's per-item outcome: every op that stores content, a task or
run line (`stores_lines`), a conversation turn (`stores_turns`), or memory rows that take
that outcome alone (`per_item_only`), takes `per_item_outcome` at the top of its input,
answers `withheld` and `withheld_from_readers` on each row it stores and `applied` once,
and proves the option by `ignored_args` alone; no entry model takes it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, get_args, get_origin

import pytest
from pydantic import BaseModel

from scripts.codegen.common import applied_fields
from server.memory.api.models_labels import PerItemApplied, PerItemOutcomeField, PerItemRow
from server.operations.applied_fields import APPLIED_FIELDS
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

# Ops whose request stores no content row, each with its reason; reviewed like code.
PER_ITEM_EXEMPT: dict[str, str] = {}

CARRIER_OPS = sorted(
    op.name
    for op in ALL_OPERATIONS
    if (op.stores_content or op.stores_lines or op.stores_turns or op.per_item_only)
    and op.name not in PER_ITEM_EXEMPT
)

# Ops that store no new content but take the option to share a kept row they revise,
# answering the shared row's parts.
SHARE_OPS: tuple[str, ...] = ("memory.update_by_id",)

# The answer of each multi-row carrier: the list field whose rows carry the outcome.
ROW_LISTS: dict[str, str] = {
    "knowledge.bulk_add": "written",
    "memory.append_batch": "written",
    "memory.bulk_set": "written",
    "memory.import": "results",
    "memory.set_from_messages": "written",
}


def _row_model(annotation: Any) -> type[BaseModel] | None:
    """The model of a list field's rows, None for any other field."""
    args = [a for a in get_args(annotation) if a is not type(None)]
    if get_origin(annotation) is list:
        found = args[0]
    elif args and get_origin(args[0]) is list:
        found = get_args(args[0])[0]
    else:
        return None
    return found if isinstance(found, type) and issubclass(found, BaseModel) else None


def test_the_carrier_set_is_every_op_that_stores_content_a_line_or_a_turn() -> None:
    assert CARRIER_OPS == [
        "conversation.append",
        "conversation.import",
        "conversation.save_message",
        "knowledge.bulk_add",
        "knowledge.upsert",
        "memory.append_batch",
        "memory.bulk_set",
        "memory.import",
        "memory.pin",
        "memory.set",
        "memory.set_from_messages",
        "question.answer",
        "question.ask",
        "run.complete",
        "run.intent",
        "run.progress",
        "task.complete",
        "task.fail",
        "task.progress",
        "task.wont_do",
        "working_memory.append",
        "working_memory.replace",
        "working_memory.set",
    ]
    for name in PER_ITEM_EXEMPT:
        assert OPERATIONS_BY_NAME[name].stores_content
    # An op stores content, a line, a turn or rows that take the outcome alone, never two:
    # a line or a turn is no memory row, and a row takes the label of its writer's reads or
    # none.
    marked = [
        op.name
        for op in ALL_OPERATIONS
        if op.stores_content + op.stores_lines + op.stores_turns + op.per_item_only > 1
    ]
    assert marked == []


def test_task_cancel_and_reopen_take_no_option() -> None:
    """`task.wont_do` has an input of its own; the ops that shared it store no line."""
    for name in ("task.cancel", "task.reopen"):
        assert "per_item_outcome" not in OPERATIONS_BY_NAME[name].input_model.model_fields


def carrier_faults(op: Any) -> list[str]:
    """What a carrier `op` lacks: the option on its input, `applied` on its answer, the
    row parts on its answer or its list's rows, and the option's `APPLIED_FIELDS` row."""
    faults = []
    if not issubclass(op.input_model, PerItemOutcomeField):
        faults.append("input")
    if not issubclass(op.output_model, PerItemApplied):
        faults.append("applied")
    if op.name in ROW_LISTS:
        rows = _row_model(op.output_model.model_fields[ROW_LISTS[op.name]].annotation)
        if rows is None or not issubclass(rows, PerItemRow):
            faults.append("rows")
    elif not issubclass(op.output_model, PerItemRow):
        faults.append("row")
    if APPLIED_FIELDS.get(op.name, {}).get("per_item_outcome") != "":
        faults.append("applied_fields")
    return faults


@pytest.mark.parametrize("name", CARRIER_OPS)
def test_a_carrier_takes_the_option_and_answers_the_outcome(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert carrier_faults(op) == []
    if name in ROW_LISTS:
        assert not issubclass(op.output_model, PerItemRow)


@pytest.mark.parametrize("op", ALL_OPERATIONS, ids=lambda op: op.name)
def test_no_entry_model_takes_the_option(op: Any) -> None:
    for field in op.input_model.model_fields.values():
        rows = _row_model(field.annotation)
        assert rows is None or "per_item_outcome" not in rows.model_fields


def test_the_option_is_proven_by_ignored_args_alone() -> None:
    for name, fields in APPLIED_FIELDS.items():
        if "per_item_outcome" in fields:
            assert fields["per_item_outcome"] == "", name
            assert name in CARRIER_OPS or name in SHARE_OPS
        assert "entries[].per_item_outcome" not in fields
    applied_fields()


@pytest.mark.parametrize("name", SHARE_OPS)
def test_a_share_op_takes_the_option_and_answers_the_row(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert not op.stores_content
    assert "per_item_outcome" in op.input_model.model_fields
    assert issubclass(op.output_model, PerItemRow)
    assert APPLIED_FIELDS[name]["per_item_outcome"] == ""


def test_an_op_that_stores_content_without_the_carriers_fails() -> None:
    class Bare(BaseModel):
        value: str = ""

    op = SimpleNamespace(name="memory.synthetic", input_model=Bare, output_model=Bare)
    assert carrier_faults(op) == ["input", "applied", "row", "applied_fields"]

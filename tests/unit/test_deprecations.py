"""`DEPRECATIONS` names real ops and fields, and reads without importing the module: each
row is a call with literal arguments that `ast` reads back as the row itself."""

from __future__ import annotations

import ast
from typing import get_args

from server.core.paths import REPO_ROOT
from server.operations.deprecations import DEPRECATIONS, Deprecation, Side, Status
from server.operations.registry import OPERATIONS_BY_NAME

MODULE = REPO_ROOT / "server" / "operations" / "deprecations.py"


def _rows_read_with_ast() -> list[Deprecation]:
    """The `DEPRECATIONS` rows as the module's text holds them, each built from the
    literal arguments of its call; a row that is no such call fails."""
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    (assigned,) = [
        node.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "DEPRECATIONS"
    ]
    assert isinstance(assigned, ast.Tuple)
    rows = []
    for call in assigned.elts:
        assert isinstance(call, ast.Call) and isinstance(call.func, ast.Name), ast.dump(call)
        assert call.func.id == Deprecation.__name__
        rows.append(
            Deprecation(
                *(ast.literal_eval(a) for a in call.args),
                **{k.arg: ast.literal_eval(k.value) for k in call.keywords if k.arg},
            )
        )
    return rows


def test_every_row_is_a_call_with_literal_arguments() -> None:
    assert _rows_read_with_ast() == list(DEPRECATIONS)


def test_every_row_holds_against_its_op() -> None:
    """A `deprecated` field is still served and goes at the op's next contract; a
    `changed` field is served, changed at a contract the op has reached or rises to next; a
    `removed` field is gone by the op's contract, a removed input still accepted and named
    in `ignored_args`, and a removed op is no longer served."""
    from server.transport.arg_check import ignored_block

    for row in DEPRECATIONS:
        assert row.side in get_args(Side) and row.status in get_args(Status), row
        assert row.contract >= 1 and row.instead.endswith("."), row
        op = OPERATIONS_BY_NAME.get(row.op)
        if row.status == "removed" and row.field == "":
            assert op is None, row
            continue
        assert op is not None, row
        fields = (op.input_model if row.side == "input" else op.output_model).model_fields
        if row.status == "deprecated":
            assert row.field in fields and row.contract == op.contract + 1, row
        elif row.status == "changed":
            assert row.field in fields and row.contract <= op.contract + 1, row
        else:
            assert row.field not in fields and row.contract <= op.contract, row
            if row.side == "input":
                assert row.field in ignored_block(op, {row.field: 1}).get("ignored_args", ()), row


def test_knowledge_get_announces_the_shared_coverage_at_its_next_contract() -> None:
    """Contract 2 makes `coverage` the shared block and takes each item's report out of its
    `coverage`: both rows announce it a contract ahead, while the report is already under
    `extraction`."""
    op = OPERATIONS_BY_NAME["knowledge.get"]
    rows = {r.field: (r.side, r.status, r.contract) for r in DEPRECATIONS if r.op == op.name}
    assert rows == {
        "coverage": ("output", "changed", op.contract + 1),
        "items": ("output", "changed", op.contract + 1),
    }
    assert "extraction" in op.output_model.model_fields


def test_the_unset_explain_and_bodies_of_memory_search_are_announced() -> None:
    rows = {r.field: r for r in DEPRECATIONS if r.op == "memory.search"}
    assert set(rows) == {"explain", "bodies"}
    assert all((r.side, r.status) == ("input", "changed") for r in rows.values())


def test_a_row_that_removes_nested_fields_names_paths_its_op_no_longer_serves() -> None:
    """A `removes` path is under the row's field of a `changed` output row, and gone from
    the op's output once the op is at the row's contract."""
    from server.operations.stable_contracts import flatten, top_field

    rows = [r for r in DEPRECATIONS if r.removes]
    assert rows
    for row in rows:
        assert (row.side, row.status) == ("output", "changed"), row
        op = OPERATIONS_BY_NAME[row.op]
        served = flatten(op.output_model, side="output")
        for path in row.removes:
            assert top_field(path) == row.field and path != row.field, row
            assert (path in served) == (op.contract < row.contract), (row, path)

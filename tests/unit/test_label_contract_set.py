"""Every stable op that labels what it stores is at the contract that refuses a bot's write
declaring nothing after reading nothing and drops `label_unchecked_reason` from its answer;
the deprecation table names that change on each of them, and no row announces a field its
op no longer serves. The pull request gate's replay of the rise is in
`test_stable_contract_gate.py`.

The set is read from the registry, so an op flagged `stores_content` later joins it."""

from __future__ import annotations

from server.operations.deprecations import DEPRECATIONS, Side, Status
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.stable_contracts import flatten, top_field

LABEL_CONTRACT_OPS = sorted(
    op.name for op in ALL_OPERATIONS if op.stores_content and op.maturity == "stable"
)
REASON = "label_unchecked_reason"
# The contract that refuses the write.
REFUSED_AT = 2


def _paths(name: str, side: Side) -> list[str]:
    """The flat paths of the op's input or output."""
    op = OPERATIONS_BY_NAME[name]
    return list(flatten(op.input_model if side == "input" else op.output_model, side=side))


def _carriers(name: str, side: Side, field: str) -> set[str]:
    """The top-level fields of the op's input or output under which a path ends in
    `field`: the field itself on a single write, its entry or outcome list on a bulk op."""
    return {top_field(p) for p in _paths(name, side) if p == field or p.endswith(f".{field}")}


def _rows(side: Side, *statuses: Status) -> set[tuple[str, str]]:
    """The (op, field) of each row on `side` at the refusing contract, of any status when
    none is named."""
    return {
        (d.op, d.field)
        for d in DEPRECATIONS
        if d.side == side and d.contract == REFUSED_AT and (not statuses or d.status in statuses)
    }


def test_every_stable_content_writer_is_at_the_refusing_contract() -> None:
    assert "memory.set" in LABEL_CONTRACT_OPS
    below = [n for n in LABEL_CONTRACT_OPS if OPERATIONS_BY_NAME[n].contract < REFUSED_AT]
    assert below == []


def test_every_labels_input_has_its_changed_row() -> None:
    """`labels` keeps its shape and changes meaning, which a `changed` row names."""
    held = {(n, top) for n in LABEL_CONTRACT_OPS for top in _carriers(n, "input", "labels")}
    assert {n for n, _ in held} == set(LABEL_CONTRACT_OPS)
    assert sorted(held - _rows("input", "changed")) == []


def test_no_op_serves_the_reason_and_its_rows_name_it_removed() -> None:
    """The reason is gone from every output, and each row that names the field itself says
    it is removed: a `deprecated` row would announce a removal still to come."""
    assert [n for n in LABEL_CONTRACT_OPS if _carriers(n, "output", REASON)] == []
    named = [d for d in DEPRECATIONS if d.field == REASON]
    assert named and {d.status for d in named} == {"removed"}
    # A bulk op's row names the entry's field among the paths its change removes.
    nested = {d.op for d in DEPRECATIONS if any(p.endswith(f".{REASON}") for p in d.removes)}
    assert sorted({d.op for d in named} | nested) == LABEL_CONTRACT_OPS


def test_every_deprecated_output_row_names_a_field_of_its_op() -> None:
    """A row that announces an output field going names one its op still serves."""
    stale = [
        (d.op, d.field)
        for d in DEPRECATIONS
        if d.side == "output"
        and d.status == "deprecated"
        and d.field not in {top_field(p) for p in _paths(d.op, "output")}
    ]
    assert stale == []

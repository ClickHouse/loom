"""Every stable op that labels what it stores is pinned, and the deprecation table
announces, a contract ahead, that a bot's write declaring nothing after reading nothing is
refused there instead of stored with `label_checked: false`.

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


def _carriers(name: str, side: Side, field: str) -> set[str]:
    """The top-level fields of the op's input or output under which a path ends in
    `field`: the field itself on a single write, its entry or outcome list on a bulk op."""
    op = OPERATIONS_BY_NAME[name]
    paths = flatten(op.input_model if side == "input" else op.output_model, side=side)
    return {top_field(p) for p in paths if p == field or p.endswith(f".{field}")}


def _rows(side: Side, *statuses: Status) -> set[tuple[str, str]]:
    """The (op, field) of each row on `side` at the refusing contract, of any status when
    none is named."""
    return {
        (d.op, d.field)
        for d in DEPRECATIONS
        if d.side == side and d.contract == REFUSED_AT and (not statuses or d.status in statuses)
    }


def test_every_stable_content_writer_is_pinned() -> None:
    assert "memory.set" in LABEL_CONTRACT_OPS
    unpinned = [n for n in LABEL_CONTRACT_OPS if OPERATIONS_BY_NAME[n].contract < 1]
    assert unpinned == []


def test_every_labels_input_has_its_changed_row() -> None:
    """`labels` keeps its shape and changes meaning, which a `changed` row announces."""
    held = {(n, top) for n in LABEL_CONTRACT_OPS for top in _carriers(n, "input", "labels")}
    assert {n for n, _ in held} == set(LABEL_CONTRACT_OPS)
    assert sorted(held - _rows("input", "changed")) == []


def test_every_carrier_of_the_reason_has_its_row() -> None:
    """Removing the reason is a breaking change, which the gate allows only under a
    released row naming the top-level field that carries it."""
    carried = {(n, top) for n in LABEL_CONTRACT_OPS for top in _carriers(n, "output", REASON)}
    assert sorted(carried - _rows("output")) == []

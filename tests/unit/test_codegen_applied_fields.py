"""The generated applied-fields table holds every field of an op with a contract.

A server a release behind names a field of a pinned op it does not know in `ignored_args`,
so every SDK, which copies `scripts.codegen.common.applied_fields()`, raises its
not-applied error for it. The identity and transport keys, which `ignored_args` never
names, and a deprecated field, which a server accepts and may name while it goes, are left
out; an explicit proof of `server/operations/applied_fields.py` wins.
"""

from __future__ import annotations

import dataclasses

from pydantic import Field

from scripts.codegen.common import applied_fields, contract_fields
from server.memory.api.models_loom_search import SearchInput
from server.operations.applied_fields import APPLIED_FIELDS
from server.operations.arguments import CARRIED_KEYS
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME

PINNED = [op for op in ALL_OPERATIONS if op.contract]


def test_a_pinned_op_has_every_field_with_no_proof() -> None:
    row = applied_fields()["search.query"]
    assert row["snippet_chars"] == ""
    assert row["query"] == ""
    assert not {"org", "namespace", "agent", "explain"} & row.keys()


def test_every_pinned_field_is_in_the_table_and_an_explicit_proof_wins() -> None:
    table = applied_fields()
    assert PINNED
    for op in PINNED:
        row, explicit = table[op.name], APPLIED_FIELDS.get(op.name, {})
        assert set(contract_fields(op)) <= row.keys(), op.name
        # An explicit row may name a key its handler names itself (knowledge.get's `explain`).
        assert not CARRIED_KEYS & (row.keys() - explicit.keys()), op.name
        for field, proof in explicit.items():
            assert row[field] == proof, (op.name, field)
    assert table["knowledge.get"]["items"] == "items"
    assert table["search.query"]["audience"] == "audience"


def test_the_rows_keep_their_order_and_add_the_contract_fields_after() -> None:
    """An explicit row keeps its order, so a not-applied error names its fields as before;
    the contract fields follow, sorted."""
    row = list(applied_fields()["search.query"])
    explicit = list(APPLIED_FIELDS["search.query"])
    assert row[: len(explicit)] == explicit
    added = [f for f in row if f not in APPLIED_FIELDS["search.query"] and f != "audience"]
    assert added == sorted(added)


def test_an_unpinned_op_keeps_its_explicit_row() -> None:
    op = OPERATIONS_BY_NAME["memory.list"]
    assert not op.contract
    assert set(applied_fields().get("memory.list", {})) < set(op.input_model.model_fields)


def test_a_deprecated_field_is_left_out() -> None:
    class Going(SearchInput):
        old_option: int | None = Field(default=None, deprecated="use snippet_chars")

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], input_model=Going)
    fields = contract_fields(op)
    assert "old_option" not in fields
    assert "snippet_chars" in fields
    assert list(fields) == sorted(fields)

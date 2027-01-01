"""The derived tables (`label_scope.DERIVED_TABLES`) against the schema and the other label
registries (docs/architecture/labels.md, "Derived rows"). A table that carries removals
holds both label columns exactly as `DEPENDENT_COLUMNS_DDL` spells them, and every read of
it takes the label condition (`test_label_scope_reads.py` reads it as a labelled table).
A table registered as resolving its source carries no label column: its rows are served
only with the source rows read under the scope, so a column would be a second rule. The one
exception is the label a decision purge records of a purged decision, whose head is gone
(`decision_sources.purged_label`); no other nested field names a label column."""

from __future__ import annotations

import re

from server.core import label_scope
from tests.unit.schema_ddl import columns, tables
from tests.unit.test_label_table_census import _DEPENDENT_TYPES

_OTHER = {
    "LABELLED_TABLES": label_scope.LABELLED_TABLES,
    "DEPENDENT_TABLES": label_scope.DEPENDENT_TABLES,
    "LABELLED_HISTORY": frozenset(label_scope.LABELLED_HISTORY),
    "UNLABELLED_TABLES": frozenset(label_scope.UNLABELLED_TABLES),
}


def test_every_derived_table_is_a_table_of_the_schema() -> None:
    missing = {t for t in label_scope.DERIVED_TABLES if t.removeprefix("loom.") not in tables()}
    assert not missing, sorted(missing)


def test_a_carrying_table_holds_the_dependent_columns_as_spelled() -> None:
    assert label_scope.CARRYING_DERIVED, "no derived table carries removals"
    for table in label_scope.CARRYING_DERIVED:
        stored = columns(table.removeprefix("loom."))
        assert {c: stored.get(c) for c in _DEPENDENT_TYPES} == _DEPENDENT_TYPES, table


# The label fields a resolving table may hold inside a column: the label a decision purge
# records of a purged decision's head, which the cascade counts read as the head's columns.
_RECORDED_LABELS = {("loom.decision_sources", "purged_label")}


def test_a_table_that_resolves_its_source_holds_no_label_column() -> None:
    """Fails when a resolving table holds a label column, or a label field nested in a
    column other than a purge's recorded label: a second rule needs its own decision."""
    nested: set[tuple[str, str]] = set()
    for table, rule in label_scope.DERIVED_TABLES.items():
        if rule == "resolves_source":
            stored = columns(table.removeprefix("loom."))
            held = set(stored) & set(label_scope.HEAD_COLUMNS)
            assert not held, f"{table} holds {sorted(held)}: register it as carries_removals"
            nested |= {
                (table, column)
                for column, kind in stored.items()
                if any(re.search(rf"\b{h} ", kind) for h in label_scope.HEAD_COLUMNS)
            }
    assert nested == _RECORDED_LABELS


def test_the_derived_registry_shares_no_table_with_another() -> None:
    derived = set(label_scope.DERIVED_TABLES)
    for name, listed in _OTHER.items():
        assert not derived & listed, f"DERIVED_TABLES and {name} share {sorted(derived & listed)}"


def test_the_link_tables_carry_their_owners_label() -> None:
    """The tables an item's links, facets and derivation record fill copy its head's label
    set and removals, and the link ends take them through their view."""
    assert {
        "loom.item_links",
        "loom.item_link_ends",
        "loom.document_facets",
        "loom.item_derivations",
    } <= label_scope.CARRYING_DERIVED

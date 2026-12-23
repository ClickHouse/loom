"""`loom.document_facets`: an item's typed field values, one row per (item, field, value),
keyed for filters and counts; `loom.document_facet_items` holds the same rows keyed by
item, written by its materialized view only (docs/architecture/links.md#tables-and-keys).
A facet row copies its item head's label set and removals, so a facet count read through
`label_scope.where` leaves out the items a reader may not read.
"""

from __future__ import annotations

from typing import Final

# Every column of loom.document_facets, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "field",
    "value",
    "source_uri",
    "value_type",
    "value_number",
    "value_time",
    "value_version",
    "source_name",
    "rule_id",
    "revision",
    "explain",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
    "label_set_id",
    "reach_removed",
)

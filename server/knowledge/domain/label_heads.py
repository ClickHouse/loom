"""The table of each document's newest row (`loom.document_label_heads`), its key,
version, revision, deletion, label columns and writer alone: what its writers and readers
share (`store.document_label_heads`, the held rows' label term, the erasure steps)."""

from __future__ import annotations

from typing import Final

TABLE: Final = "loom.document_label_heads"
# Every column, as its view and a refresh copy them from a document's row.
COLUMNS: Final = (
    "org, namespace, source_uri, version, revision, superseded_at, ingested_at, "
    "input_namespaces, label_set_id, reach_removed, derived_from_run, agent, user_id, "
    "session_id, actor, source_class"
)

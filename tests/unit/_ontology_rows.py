"""Stored rows of `loom.namespace_ontology`, for the tests of the ontology document and of
its export."""

from __future__ import annotations

from typing import Any


def stored_row(kind: str, name: str, status: str = "accepted", **fields: Any) -> dict[str, Any]:
    """A stored row of loom.namespace_ontology, every column at its default but `fields`."""
    return {
        "kind": kind,
        "name": name,
        "status": status,
        "description": "",
        "cardinality": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        "usage_notes": "",
        "code_refs": [],
        "transitive": 0,
        "entity_spec": "",
        "derived_json": "",
        "parent_type": "",
        **fields,
    }

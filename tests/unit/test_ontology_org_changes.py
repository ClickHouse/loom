"""The org changes a namespace's list names (`namespace_ontology.org_changes`) and what
each does there (`ontology_consequences.org_change_effect`): by the kind of change, the
namespace's state of the term and the namespace's kind."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.identity.app.namespace_ontology import ORG_CHANGES_DAYS, org_changes
from server.identity.domain import ontology_layers as layers
from server.identity.domain.ontology_consequences import org_change_effect

NOW = datetime(2026, 12, 20, 12, 0, 0)
RECENT = NOW - timedelta(days=1)
OLD = NOW - timedelta(days=ORG_CHANGES_DAYS + 1)


def _row(name: str, status: str, kind: str = "entity_type", **fields: Any) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": name,
        "status": status,
        "description": "",
        "usage_notes": "",
        "cardinality": "",
        "transitive": 0,
        "parent_type": "",
        "inverse": "",
        "direction": "",
        "authority_class": "",
        "from_types": [],
        "to_types": [],
        "attributes": "[]",
        "aliases": [],
        "code_refs": [],
        "entity_spec": "",
        "created_by": "ann",
        "created_at": RECENT,
        "updated_at": RECENT,
        **fields,
    }


def _effect(change: str, org: dict[str, Any], own: dict[str, Any] | None, **kw: Any) -> str:
    kind, name = str(org["kind"]), str(org["name"])
    term = layers.merge_key(kind, name, org, own)
    return org_change_effect(
        change, kind, name, term, namespace="billing", tracker=kw.get("tracker", False)
    )


@pytest.mark.parametrize(
    ("kind", "tracker", "words"),
    [
        ("entity_type", False, "extraction offers it here"),
        ("relation_verb", False, "facts and links use it here"),
        ("relation_verb", True, "links use it here"),
        ("attribute", False, "items here can carry it"),
    ],
)
def test_an_added_org_term_says_what_uses_it_here(kind: str, tracker: bool, words: str) -> None:
    assert _effect("added", _row("customer", "accepted", kind), None, tracker=tracker) == words


def test_each_state_of_the_namespace_words_an_org_change() -> None:
    """Fails when a copy, a hide or a term pending at the org reads as a change that
    reaches the namespace."""
    org = _row("customer", "accepted")
    copy = _row("customer", "accepted", description="Ours.")
    assert _effect("changed", org, None) == "billing follows the change"
    assert (
        _effect("changed", org, copy)
        == "billing keeps its copy; following the org again takes the change"
    )
    assert _effect("added", org, copy) == "billing's own customer stays, as a copy"
    assert _effect("changed", org, _row("customer", "tombstoned_follows")) == (
        "hidden in billing; nothing changes here"
    )
    assert _effect("added", _row("customer", "pending"), None) == (
        "pending at the org; nothing changes here until an org admin accepts it"
    )


def test_a_retire_keeps_a_copy_and_names_the_code_refs_a_follow_kept() -> None:
    retired = _row("customer", "tombstoned")
    assert _effect("retired", retired, None) == "it no longer applies here"
    follow = _row("customer", "follows", code_refs=["r:a.py#Customer"])
    assert _effect("retired", retired, follow) == (
        "it no longer applies here; billing's code refs are kept"
    )
    assert _effect("retired", retired, _row("customer", "accepted")) == (
        "billing's copy keeps applying"
    )


def test_a_seed_relation_change_ends_with_its_memory_facts_use_here() -> None:
    """Fails when a change of a seed relation's use leaves out whether memory facts use it
    in the namespace, or says so in a tracker namespace, which keeps no memory facts."""
    used = _row("caused_by", "accepted", "relation_verb")
    assert _effect("changed", used, None) == (
        "billing follows the change; memory facts here use it: facts written as causes "
        "read as caused_by"
    )
    assert _effect("changed", _row("caused_by", "unused", "relation_verb"), None) == (
        "billing follows the change; memory facts here do not use it"
    )
    assert _effect("changed", used, _row("caused_by", "unused", "relation_verb")) == (
        "billing follows the change; billing keeps its own memory-facts use"
    )
    assert _effect("changed", used, None, tracker=True) == "billing follows the change"
    hidden = _row("caused_by", "tombstoned_unused", "relation_verb")
    assert _effect("hidden", hidden, None) == "it no longer applies here"
    copy = _row("caused_by", "accepted", "relation_verb", inverse="led_to")
    assert _effect("hidden", hidden, copy) == "billing's copy keeps applying"


def test_org_changes_lists_the_window_latest_first_and_a_tracker_reads_verbs_alone() -> None:
    rows = [
        _row("customer", "accepted", created_at=OLD, updated_at=RECENT),
        _row("invoice", "accepted", updated_at=RECENT - timedelta(hours=1)),
        _row("ticket", "tombstoned", created_at=OLD, updated_at=RECENT - timedelta(hours=2)),
        _row("blocks", "tombstoned_unused", "relation_verb", updated_at=NOW),
        _row("old", "accepted", created_at=OLD, updated_at=OLD),
    ]
    terms = layers.merge([], {(r["kind"], r["name"]): r for r in rows})
    listed = org_changes(terms, rows, NOW, namespace="billing", tracker=False)
    assert [(c.name, c.change, c.by) for c in listed] == [
        ("blocks", "hidden", "ann"),
        ("customer", "changed", "ann"),
        ("invoice", "added", "ann"),
        ("ticket", "retired", "ann"),
    ]
    tracked = org_changes(terms, rows, NOW, namespace="ops", tracker=True)
    assert [c.name for c in tracked] == ["blocks"]

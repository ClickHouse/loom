"""`ontology_hash`: a term's digest covers what it says, never who changed it or when, with
its sets sorted and every field at its default left out, so a field a later build adds
changes no digest of a term that does not set it."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import Any

from server.identity.domain.ontology_hash import ABSENT, form, term_sha256

TERM: dict[str, Any] = {
    "kind": "relation_verb",
    "name": "customer_of",
    "status": "accepted",
    "description": "A person pays for the product.",
    "aliases": ["client_of", "buyer_of"],
    "from_types": ["entity:person"],
    "code_refs": ["r1:b.py", "r1:a.py"],
    "code_refs_hidden": 2,
}


def test_the_form_sorts_sets_and_drops_defaults_and_unhashed_fields() -> None:
    fields = {
        **TERM,
        "usage_notes": "",
        "transitive": False,
        "inverse": "",
        "attributes": [],
        "entity": None,
        "cardinality": "",
        "created_by": "ann",
        "updated_at": "2026-05-01T12:00:00",
        "source": "file:ontology.yaml",
    }
    assert form(fields) == {
        "kind": "relation_verb",
        "name": "customer_of",
        "status": "accepted",
        "description": "A person pays for the product.",
        "aliases": ["buyer_of", "client_of"],
        "from_types": ["entity:person"],
        "code_refs": ["r1:a.py", "r1:b.py"],
        "code_refs_hidden": 2,
    }


def test_a_term_hashes_its_form_as_compact_sorted_json() -> None:
    text = json.dumps(form(TERM), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert term_sha256(TERM) == sha256(text.encode()).hexdigest()


def test_fields_a_later_build_adds_at_their_defaults_hash_as_this_form() -> None:
    # A row read by a build that knows more fields hashes alike while they are unset, so
    # two builds serving side by side never refuse each other's digest.
    later = {**TERM, "parent_type": "", "follow": None, "memory_facts": False, "source": ""}
    assert term_sha256(later) == term_sha256(TERM)


def test_order_authors_and_times_change_no_digest_and_content_does() -> None:
    moved = {**TERM, "aliases": ["buyer_of", "client_of"], "code_refs": ["r1:a.py", "r1:b.py"]}
    assert term_sha256(moved) == term_sha256(TERM)
    assert term_sha256({**TERM, "created_by": "bob", "updated_at": "later"}) == term_sha256(TERM)
    for change in (
        {"status": "pending"},
        {"description": "A company pays."},
        {"aliases": ["client_of"]},
        {"code_refs_hidden": 1},
        {"attributes": [{"name": "tier", "type": "keyword"}]},
    ):
        assert term_sha256({**TERM, **change}) != term_sha256(TERM), change


def test_no_row_is_absent() -> None:
    assert term_sha256(None) == ABSENT == "absent"
    assert term_sha256({}) != ABSENT

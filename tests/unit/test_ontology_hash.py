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


def test_a_hashed_field_at_its_default_hashes_as_the_term_without_it() -> None:
    # A field joins the digest only on the terms that set it, so a build that covers one
    # more digests an unchanged term as a build that does not know it.
    bare = {k: v for k, v in TERM.items() if k != "code_refs_hidden"}
    for default in (
        {"usage_notes": ""},
        {"transitive": False},
        {"code_refs_hidden": 0},
        {"attributes": []},
        {"entity": None},
        {"parent_type": ""},
    ):
        assert term_sha256({**bare, **default}) == term_sha256(bare), default
        assert term_sha256({**bare, **{k: "set" for k in default}}) != term_sha256(bare)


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
        {"parent_type": "service"},
    ):
        assert term_sha256({**TERM, **change}) != term_sha256(TERM), change


def test_no_row_is_absent_and_no_digest_is() -> None:
    assert ABSENT == "absent"
    assert term_sha256({}) != ABSENT

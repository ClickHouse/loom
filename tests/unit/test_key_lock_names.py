"""A key and a document source take one lock name for a target and its derived shadow, so
writes under the two names serialize, and a build that never writes a shadow takes it too."""

from __future__ import annotations

from server.core import naming
from server.knowledge.app.source_claims import claim_name
from server.memory.store.key_write_lock import lock_name, record_lock_name


def test_a_key_has_one_lock_across_target_and_shadow() -> None:
    target = lock_name("acme", "notes", "agent-1", "-", "-", "k")
    assert lock_name("acme", naming.shadow_of("notes"), "agent-1", "-", "-", "k") == target
    assert lock_name("acme", "other", "agent-1", "-", "-", "k") != target


def test_a_record_key_has_one_lock_across_target_and_shadow() -> None:
    target = record_lock_name("acme", "notes", "contact", "k")
    assert record_lock_name("acme", naming.shadow_of("notes"), "contact", "k") == target
    assert record_lock_name("acme", "notes", "other", "k") != target
    assert target != lock_name("acme", "notes", "contact", "-", "-", "k")


def test_a_source_has_one_claim_across_target_and_shadow() -> None:
    uri = "https://example.com/a"
    assert claim_name("acme", naming.shadow_of("notes"), uri) == claim_name("acme", "notes", uri)
    assert claim_name("acme", "notes", uri) == f"knowledge-source:acme:notes:{uri}"

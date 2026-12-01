"""A crawl update's audit row names its readmissions and item changes, never an address."""

from __future__ import annotations

from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import sources
from server.knowledge.app.crawl_sources import audit_hash


def test_a_crawl_update_audits_readmissions_as_keyed_hashes_and_counts_items() -> None:
    update = KnowledgeSourceUpdateInput(
        org="team",
        namespace="shared-space",
        name="workspace",
        crawl_readmit=["Person@Example.com"],
    )
    proof = {"subject_hashes": [], "read_scopes": [], "write_denials": [], "members": 1}
    response = {"name": "workspace", "crawl_proof": proof, "added": [{"id": "a"}], "removed": []}
    row = sources.source_update_audit_subject(update, response)
    assert row["readmitted"] == [audit_hash("person", "person@example.com")]
    assert (row["items_added"], row["items_removed"]) == (1, 0)
    assert "person@example.com" not in repr(row).lower()

"""A listed copy counts every live chunk of its revision, embedding stubs included, with
the same statement under both authorities: the count serves no chunk, so it reads the
chunks ClickHouse reads as live whatever chunk version the head records
(docs/architecture/storage-authority.md, "Knowledge search")."""

from __future__ import annotations

import pytest

from server.knowledge.store import source_documents as store
from tests.unit.ch_fake import RecordingCH

NS = "acl-" + "1" * 24
URI = "gdrive:file#11111111-1111-4111-8111-111111111111"


@pytest.fixture
def world(monkeypatch):
    ch = RecordingCH().on("FROM loom.chunks", [{"chunk_count": 12}])
    ch.install(monkeypatch, "server.knowledge.store.source_documents")
    return ch


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_count_reads_every_live_logical_chunk_of_the_revision(world, monkeypatch, postgres):
    monkeypatch.setattr(store.pg, "enabled", lambda: postgres)
    assert await store.list_chunk_count("acme", NS, URI, 3) == 12
    [statement] = world.calls
    assert statement.params == {"org": "acme", "ns": NS, "uri": URI, "revision": 3}
    assert "uniqExact(embedding_model, chunk_idx)" in statement.sql
    assert "embedding_dim" not in statement.sql
    assert "doc_superseded_at IS NULL" in statement.sql and "chunk_supersessions" in statement.sql
    assert "JSONExtractUInt(chunk_metadata, 'revision') = {revision:UInt64}" in statement.sql
    assert "doc_version =" not in statement.sql

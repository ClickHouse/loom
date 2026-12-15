"""knowledge.get and the document's drafts: a failed drafts read leaves the drafts out of
the answer with a degradation note, and never fails the read of the document."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads, drafts, source_access
from server.knowledge.store import documents
from server.observability import degradations

URI = "runbooks/deploy.md"


async def test_a_failed_drafts_read_leaves_the_drafts_out(monkeypatch: pytest.MonkeyPatch) -> None:
    row = documents.DocumentRow(
        org="acme",
        namespace="team",
        source_uri=URI,
        doc_id="22222222-2222-4222-8222-222222222222",
        content="# Deploy\n",
        title="Deploy",
        version=10,
        revision=3,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
        change_note="adds the wait",
    )
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
    monkeypatch.setattr(drafts, "get_reads", AsyncMock(side_effect=ConnectionError("cut off")))
    degradations.begin()
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org="acme", namespace="team", source_uri=URI, draft="mine")
    )
    assert (out.found, out.revision, out.content, out.change_note) == (
        True,
        3,
        "# Deploy\n",
        "adds the wait",
    )
    assert (out.your_draft, out.draft, out.drafts) == (None, None, None)
    assert "knowledge.get: drafts_unread (ConnectionError)" in degradations.current()

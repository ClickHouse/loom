"""`knowledge.get` answers the document's description beside its title, tags and
metadata, the four fields an upsert replaces whole: of the namespace's own document and
of a mirrored copy, and of a read by revision, answered whole or as passages. A document
that is not there, or deleted since the revision read, answers none."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads
from server.knowledge.store import documents as documents_store
from server.knowledge.store import past_time as past_store
from tests.unit.test_document_past_time import NS, ORG, URI, _head, _passage, _stamp
from tests.unit.test_document_past_time import now as now  # the fixture

DESCRIPTION = "How the team rolls back a release."


@pytest.mark.parametrize("mirrored", [False, True], ids=["own", "mirrored copy"])
def test_get_answers_the_description(mirrored: bool) -> None:
    """Fails when a read drops the description a guarded edit must send back to keep, or
    answers a document without one as null instead of ''."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    described = _head(at, 1, revision=1, title="Rollback", description=DESCRIPTION)
    got = document_reads._get_output(described, URI, mirrored=mirrored)
    assert (got.title, got.description) == ("Rollback", DESCRIPTION)
    assert document_reads._get_output(_head(at, 1, revision=1), URI).description == ""
    assert document_reads._get_output(None, URI).description is None


async def test_a_read_by_revision_answers_todays_description(
    now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read by revision answers today's title without today's description,
    whether it answers the head revision whole or an earlier one as passages, or answers
    either for a document deleted since."""
    stamp = _stamp(now, 60.0)
    head = _head(now, stamp + 1, revision=2, title="Rollback", description=DESCRIPTION)
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=head))
    monkeypatch.setattr(
        past_store, "passages_of_revision", AsyncMock(return_value=[_passage(now, stamp, 1)])
    )
    for revision, level in ((2, "exact"), (1, "identified")):
        got = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=revision)
        )
        assert (got.as_recorded, got.title, got.description) == (level, "Rollback", DESCRIPTION)
    deleted = head.model_copy(update={"superseded_at": now})
    monkeypatch.setattr(documents_store, "get_one", AsyncMock(return_value=deleted))
    got = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, revision=1)
    )
    assert (got.found, got.since, got.title, got.description) == (True, "deleted", None, None)

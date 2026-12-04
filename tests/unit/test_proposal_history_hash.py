"""Proposal review hashes cover the complete value shown from its revision."""

from datetime import datetime

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import curation
from server.memory.store.history import HistoryVersion


@pytest.mark.parametrize(
    ("stored", "value"),
    [
        ('{"keep":1,"first":null}', {"keep": 1, "first": None}),
        ('"candidate fact"', "candidate fact"),
        ("candidate fact", "candidate fact"),
    ],
)
async def test_review_history_hashes_the_complete_decoded_value(monkeypatch, stored, value):
    from server.memory import store
    from server.memory.app.search import pg_validation

    revision = HistoryVersion.from_row(
        {
            "memory_id": "m",
            "version": 1,
            "value": stored,
            "confidence": 1,
            "source_trace": "",
            "redaction_reason": "",
            "created_at": datetime(2000, 1, 1),
            "status": "proposed",
        }
    )

    async def history(*args, **kwargs):
        return [revision]

    async def no_high(*args, **kwargs):
        return set()

    async def admitted(*args, **kwargs):
        return False

    async def audit(*args, **kwargs):
        return None

    monkeypatch.setattr(store, "list_history", history)
    monkeypatch.setattr(store, "high_memory_ids", no_high)
    monkeypatch.setattr(pg_validation, "admit", admitted)
    monkeypatch.setattr(curation._audit, "emit_many", audit)
    result = await curation.handle_memory_history(
        MemoryHistoryInput(org="o", namespace="n", agent="*", memory_key="candidate", limit=1)
    )
    assert result.rows[0].value == value
    assert result.rows[0].content_sha256 == sha256_value(value)

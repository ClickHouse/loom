"""Proposal review hashes cover the complete value shown from its revision."""

from datetime import datetime

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import curation
from server.memory.store.history import HistoryVersion


@pytest.mark.parametrize("memory_id", ["invalid", "1", "00000000-0000-0000-0000-00000000000z"])
def test_history_refuses_invalid_memory_ids(memory_id):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        MemoryHistoryInput(
            org="o", namespace="n", agent="*", memory_key="candidate", memory_id=memory_id
        )


def test_history_memory_id_is_optional_and_normalized():
    assert (
        MemoryHistoryInput(org="o", namespace="n", agent="*", memory_key="candidate").memory_id
        == ""
    )
    assert (
        MemoryHistoryInput(
            org="o",
            namespace="n",
            agent="*",
            memory_key="candidate",
            memory_id="00000000-0000-0000-0000-00000000000A",
        ).memory_id
        == "00000000-0000-0000-0000-00000000000a"
    )


async def test_review_history_selects_the_requested_memory_before_the_limit(monkeypatch):
    from server.memory import store
    from server.memory.app.search import pg_validation

    target = HistoryVersion.from_row(
        {
            "memory_id": "00000000-0000-0000-0000-000000000001",
            "version": 1,
            "value": '{"keep":1,"first":null}',
            "source_trace": "",
            "redaction_reason": "",
            "confidence": 1,
            "created_at": datetime(2000, 1, 1),
            "status": "proposed",
        }
    )
    other = HistoryVersion.from_row(
        {
            "memory_id": "00000000-0000-0000-0000-000000000002",
            "version": 2,
            "value": '"deleted other writer"',
            "source_trace": "",
            "redaction_reason": "",
            "confidence": 1,
            "created_at": datetime(2000, 1, 1),
            "tombstoned_at": datetime(2000, 1, 2),
        }
    )

    async def history(*args, **kwargs):
        rows = [other, target]
        if memory_id := kwargs.get("memory_id"):
            rows = [row for row in rows if row.memory_id == memory_id]
        return rows[: kwargs["limit"]]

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
        MemoryHistoryInput(
            org="o",
            namespace="n",
            agent="*",
            memory_key="candidate",
            memory_id=target.memory_id,
            limit=1,
        )
    )
    assert len(result.rows) == 1
    assert result.rows[0].memory_id == target.memory_id
    assert result.rows[0].value == {"keep": 1, "first": None}
    assert result.rows[0].content_sha256 == sha256_value(result.rows[0].value)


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

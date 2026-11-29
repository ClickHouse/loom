from unittest.mock import AsyncMock

import pytest

from server.knowledge.store import documents
from server.memory.app import use_guidance as source
from server.memory.domain.use_guidance import guidance_for_row


@pytest.mark.asyncio
async def test_changed_source_requires_current_access_and_unambiguous_identity(monkeypatch):
    docs = AsyncMock(return_value={"public"})
    gate = AsyncMock(side_effect=lambda org, ns, **kw: ns == "team")
    monkeypatch.setattr(documents, "ordinary_live_source_uris", docs)
    monkeypatch.setattr(source, "row_in_scope", gate)
    rows = [
        {"tags": ["source-changed"], "source_resource_id": "knowledge:" + cite}
        for cite in [
            "team/public#intro",
            "hidden/doc#intro",
            "team/mirror#part",
            "team/a#b#part",
            "team/public",
        ]
    ]
    assert await source.guidance_source_states("org", rows) == [
        "changed",
        "unknown",
        "unknown",
        "unknown",
        "changed",
    ]
    docs.assert_awaited_once_with("org", "team", ["mirror", "public"])


@pytest.mark.asyncio
async def test_a_narrowed_caller_gets_recheck_source_for_a_readable_changed_source(monkeypatch):
    monkeypatch.setattr(documents, "ordinary_live_source_uris", AsyncMock(return_value={"doc"}))
    monkeypatch.setattr(source, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr("server.identity.app.request_scope.request_narrowed", lambda: True)
    row = {"tags": ["source-changed"], "source_resource_id": "knowledge:team/doc#intro"}
    [state] = await source.guidance_source_states("org", [row])
    assert state == "changed"
    guidance = guidance_for_row(
        {"status": "active"}, source_state=state, code_state="not_applicable"
    )
    assert guidance.next_step == "recheck_source"


def test_noncanonical_procedure_keeps_unknown_status():
    row = {"memory_type": "procedural", "value": '{"run_stats": "invalid"}'}
    assert source.procedure_status_for_row(row) == "unknown"

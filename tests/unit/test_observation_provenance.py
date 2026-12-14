"""Rows the observe-extract worker derives from tool
observations carry `observed` provenance, and contrast reflections `derived`,
instead of the `asserted` a worker's memory.set stamped by default; facts extracted
from a request that declares a downgrade (`imported`) carry it, once the deployment
takes the field."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.errors import ValidationError
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app.trajectory_notes import HINT_SOURCE_TRACE
from server.memory.domain.provenance import class_from_trace, source_class_for
from server.memory.domain.transcript_rows import EVENT_SOURCE_TRACE


def test_step_events_and_hints_are_observed() -> None:
    assert class_from_trace(f"{EVENT_SOURCE_TRACE}:obs:a>obs:b") == "observed"
    assert class_from_trace(HINT_SOURCE_TRACE) == "observed"
    assert source_class_for(default="asserted", source_trace=HINT_SOURCE_TRACE) == "observed"


def test_contrast_reflections_are_derived() -> None:
    trace = "contrast:74b641a8-a0fd-4d85-b988-824d087620bb<06f05f17-ee9b-47a4"
    assert source_class_for(default="asserted", source_trace=trace) == "derived"


def test_other_traces_keep_their_class() -> None:
    assert class_from_trace("observe.record") == "observed"
    assert class_from_trace("pipeline:set_from_messages|prompt=x") == "extracted"
    assert source_class_for(default="asserted", source_trace="") == "asserted"
    assert source_class_for(default="asserted", source_trace="some:other") == "asserted"


def _set_from_messages_input(**kw: Any) -> MemorySetFromMessagesInput:
    body = {"org": "o", "namespace": "n", "agent": "a", "messages": [{"content": "hi"}]}
    return MemorySetFromMessagesInput(**body, **kw)


def test_set_from_messages_takes_only_a_downgrade() -> None:
    assert _set_from_messages_input(source_class="imported").source_class == "imported"
    with pytest.raises(PydanticValidationError):
        _set_from_messages_input(source_class="asserted")


@pytest.mark.asyncio
async def test_a_declared_downgrade_reaches_every_extracted_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.set_from_messages with `source_class: imported` (an imported
    transcript) stores its facts `extracted`, the class their trace implies."""
    from server.memory.app import bulk_set
    from server.memory.app import pipeline as pipe
    from server.memory.app.pipeline_state import WorkflowState

    entries: list[Any] = []

    async def bulk(input: Any, **_kw: Any) -> Any:
        entries.extend(input.entries)
        return SimpleNamespace(written=[], skipped_blacklisted=[])

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    fact = {"key": "cache_key_scheme", "value": "The cache key hashes org and namespace."}
    for declared, stored in (("imported", "imported"), (None, "extracted")):
        entries.clear()
        state = WorkflowState(org="o", namespace="n", operator_policy="-", source_class=declared)
        state.extracted_facts = [dict(fact)]
        await pipe._step_bulk_write(state, {})
        [entry] = entries
        requested, trace = entry.source_class, entry.source_trace
        assert source_class_for(default="asserted", requested=requested, source_trace=trace) == (
            stored
        )


@pytest.mark.asyncio
async def test_a_declared_downgrade_waits_for_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request that declares a class is served while the setting is off (a
    build without the field would store its facts `extracted`), or when the replay of a
    payload queued while the setting was on is refused after it was turned off."""
    from server.memory.app.extract import handler
    from server.settings import settings

    ran: list[str | None] = []

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        ran.append(input.source_class)
        return handler.MemorySetFromMessagesOutput()

    monkeypatch.setattr(handler, "_set_from_messages", extract)
    monkeypatch.setattr(handler, "request_rule_agent", lambda agent: agent)
    imported = _set_from_messages_input(source_class="imported")

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", False)
    with pytest.raises(ValidationError, match="memory_extract_declared_source_class") as refused:
        await handler.handle_memory_set_from_messages(imported)
    assert refused.value.to_detail()["reason"] == "declared_source_class_off"
    await handler.handle_memory_set_from_messages(_set_from_messages_input())
    await handler.handle_memory_set_from_messages(imported, rule_agent="", replayed=True)
    assert ran == [None, "imported"]

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)
    await handler.handle_memory_set_from_messages(imported)
    assert ran == [None, "imported", "imported"]

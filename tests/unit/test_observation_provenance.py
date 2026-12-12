"""Rows the observe-extract worker derives from tool
observations carry `observed` provenance, and contrast reflections `derived`,
instead of the `asserted` a worker's memory.set stamped by default."""

from __future__ import annotations

from typing import Any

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


def test_a_declared_downgrade_reaches_every_extracted_fact(monkeypatch: Any) -> None:
    """memory.set_from_messages with `source_class: imported` (a backfilled
    transcript) writes its facts `imported`, not the `extracted` its trace implies."""
    import asyncio
    from types import SimpleNamespace

    from server.memory.app import bulk_set
    from server.memory.app import pipeline as pipe
    from server.memory.app.pipeline_state import WorkflowState

    entries: list[Any] = []

    async def bulk(input: Any) -> Any:
        entries.extend(input.entries)
        return SimpleNamespace(written=[], stage_ms={})

    async def no_conflict_policy(state: Any) -> bool:
        return False

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(pipe, "_newest_wins", no_conflict_policy)
    fact = {"key": "cache_key_scheme", "value": "The cache key hashes org and namespace."}
    for declared, stored in (("imported", "imported"), (None, "extracted")):
        entries.clear()
        state = WorkflowState(org="o", namespace="n", operator_policy="-", source_class=declared)
        state.extracted_facts = [dict(fact)]
        asyncio.run(pipe._step_bulk_write(state, {}))
        [entry] = entries
        assert (
            source_class_for(
                default="asserted", requested=entry.source_class, source_trace=entry.source_trace
            )
            == stored
        )


def test_set_from_messages_accepts_only_a_downgrade() -> None:
    import pytest
    from pydantic import ValidationError

    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    body = {"org": "o", "namespace": "n", "agent": "a", "messages": [{"content": "hi"}]}
    assert MemorySetFromMessagesInput(**body, source_class="imported").source_class == "imported"
    with pytest.raises(ValidationError):
        MemorySetFromMessagesInput(**body, source_class="asserted")


def test_a_declared_downgrade_waits_for_the_setting(monkeypatch: Any) -> None:
    """A build without the field would extract the request, or replay its queued
    payload, as `extracted`: the request is refused until the setting is on, and a
    replay of a payload queued while it was on runs whatever it reads now."""
    import asyncio

    import pytest

    from server.core.errors import ValidationError
    from server.memory.api.models_bulk import MemorySetFromMessagesInput
    from server.memory.app.extract import handler
    from server.settings import settings

    ran: list[str | None] = []

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        ran.append(input.source_class)
        return handler.MemorySetFromMessagesOutput()

    monkeypatch.setattr(handler, "_set_from_messages", extract)
    monkeypatch.setattr(handler, "request_rule_agent", lambda agent: agent)
    body = {"org": "o", "namespace": "n", "agent": "a", "messages": [{"content": "hi"}]}
    imported = MemorySetFromMessagesInput(**body, source_class="imported")

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", False)
    with pytest.raises(ValidationError, match="memory_extract_declared_source_class"):
        asyncio.run(handler.handle_memory_set_from_messages(imported))
    asyncio.run(handler.handle_memory_set_from_messages(MemorySetFromMessagesInput(**body)))
    asyncio.run(handler.handle_memory_set_from_messages(imported, rule_agent=""))
    assert ran == [None, "imported"]

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)
    asyncio.run(handler.handle_memory_set_from_messages(imported))
    assert ran == [None, "imported", "imported"]

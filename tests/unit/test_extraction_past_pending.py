"""`memory.set_from_messages` past a bulk write that is committed but not yet published
(503 `PUBLICATION_PENDING`, under Postgres alone): the caller is told not to repeat the
call, so its evidence links, raw-turn chunks, session summary and typed record are written
before the refusal is answered, each failure recorded as after a published write."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.pg_lease import PublicationPending
from server.memory.api.models_bulk import (
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.app import bulk_labels, bulk_set
from server.memory.app.extract import handler
from tests.unit.test_bulk_entry_labels import (  # noqa: F401 — fixtures
    _input,
    calls,
    computed,
)
from tests.unit.test_bulk_set_locks import _input as _locks_input
from tests.unit.test_bulk_set_locks import _StubCH, wire  # noqa: F401 — a fixture

STORED = [
    _BulkSetResult(memory_key="home", memory_id="m1", version=3),
    _BulkSetResult(memory_key="unchanged", memory_id="", version=0),
]


@pytest.fixture(autouse=True)
def _no_refused_intake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())


def _pending(answer: Any) -> PublicationPending:
    refusal = PublicationPending()
    refusal.answer = answer
    return refusal


class _Steps:
    """What ran after the bulk write, and the failures recorded."""

    def __init__(self) -> None:
        self.ran: list[str] = []
        self.links: list[tuple[list[str], list[tuple[str, str]]]] = []
        self.parents: list[str] = []
        self.failures: list[str] = []
        self.raises = ""

    def step(self, name: str) -> Any:
        async def run(*_a: Any, **kw: Any) -> bool:
            self.ran.append(name)
            self.parents += kw.get("parent_memory_keys") or []
            if self.raises == name:
                raise RuntimeError(f"{name} failed")
            return True

        return run

    async def link(self, _input: Any, keys: list[str], _ids: Any, **kw: Any) -> int:
        self.links.append((list(keys), list(kw.get("known_links") or [])))
        await self.step("links")()
        return 1

    async def failure(self, _input: Any, *, projection: str, **_: Any) -> None:
        self.failures.append(projection)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> _Steps:
    from server.identity.app import namespace_ontology
    from server.memory.app import pipeline

    s = _Steps()

    async def run_pipeline(_steps: Any, state: Any) -> Any:
        entries = [_BulkSetEntry(memory_key=r.memory_key, value="Lisbon") for r in STORED]
        await pipeline._write_entries(state, entries)
        return state

    async def kept(_ch: Any, _scope: Any, entries: Any) -> tuple[Any, list[Any]]:
        return entries, []

    monkeypatch.setattr(handler, "get_client", SimpleNamespace)
    monkeypatch.setattr("server.core.ch.get_client", SimpleNamespace)
    monkeypatch.setattr(pipeline, "run_pipeline", run_pipeline)
    monkeypatch.setattr(pipeline, "drop_deleted_values", kept)
    monkeypatch.setattr(bulk_labels, "_key_versions", AsyncMock(return_value={}))
    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", AsyncMock(return_value=None))
    monkeypatch.setattr(handler, "_write_source_evidence", AsyncMock(return_value=["ev-1"]))
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", s.link)
    monkeypatch.setattr(handler, "write_memory_chunks", s.step("chunks"))
    monkeypatch.setattr(handler, "_write_session_summary", s.step("summary"))
    monkeypatch.setattr(handler, "_write_inline_record_projection", s.step("record"))
    monkeypatch.setattr(handler, "record_input_projection_failure", s.failure)
    return s


def _batch(monkeypatch: pytest.MonkeyPatch, *, raises: PublicationPending | None) -> None:
    answer = AsyncMock(side_effect=raises, return_value=MemoryBulkSetOutput(written=STORED))
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", answer)


def _request(**fields: Any) -> MemorySetFromMessagesInput:
    turns = [{"role": "user", "content": "I moved to Lisbon in 2021."}]
    return MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=turns, **fields
    )


async def test_a_committed_batch_runs_the_later_steps_then_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    refusal = _pending(MemoryBulkSetOutput(written=STORED))
    _batch(monkeypatch, raises=refusal)
    with pytest.raises(PublicationPending) as told:
        await handler.handle_memory_set_from_messages(_request())
    assert told.value is refusal
    assert sorted(steps.ran) == ["chunks", "links", "summary"] and steps.failures == []
    # ClickHouse does not hold the new row yet, so it is linked by the id it was stored
    # under; the unchanged one, which it holds, is read there.
    assert steps.links == [(["unchanged"], [("home", "m1")])]
    assert steps.parents == ["home", "unchanged"]


async def test_a_published_batch_reads_the_rows_it_links(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    _batch(monkeypatch, raises=None)
    out = await handler.handle_memory_set_from_messages(_request())
    assert [r.memory_key for r in out.written] == ["home", "unchanged"]
    assert steps.links == [(["home", "unchanged"], [])]


@pytest.mark.parametrize(
    ("step", "projection"),
    [
        ("links", "memory_belief_sources"),
        ("chunks", "memory_chunks"),
        ("summary", "session_summaries"),
    ],
)
@pytest.mark.parametrize("published", [True, False])
async def test_a_step_that_fails_is_recorded_whether_the_batch_was_published(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps, step: str, projection: str, published: bool
) -> None:
    steps.raises = step
    refusal = None if published else _pending(MemoryBulkSetOutput(written=STORED))
    _batch(monkeypatch, raises=refusal)
    if published:
        await handler.handle_memory_set_from_messages(_request())
    else:
        with pytest.raises(PublicationPending):
            await handler.handle_memory_set_from_messages(_request())
    assert sorted(steps.ran) == ["chunks", "links", "summary"]
    assert steps.failures == [projection]


async def test_a_record_batch_links_and_projects_its_record_then_answers_the_refusal(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord

    async def typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        answer = LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m")
        return ExtractedRecord(record={"city": "Lisbon"}), answer

    async def kept(_ch: Any, _scope: Any, entries: Any) -> tuple[Any, list[Any]]:
        return entries, []

    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", typed)
    monkeypatch.setattr("server.memory.app.pipeline.drop_deleted_values", kept)
    refusal = _pending(MemoryBulkSetOutput(written=STORED[:1]))
    _batch(monkeypatch, raises=refusal)
    with pytest.raises(PublicationPending) as told:
        await handler.handle_memory_set_from_messages(
            _request(memory_key="home", record_schema={"city": "string"})
        )
    assert told.value is refusal
    assert steps.ran == ["links", "record"] and steps.links == [([], [("home", "m1")])]


async def test_a_refusal_with_no_answer_runs_no_later_step(
    monkeypatch: pytest.MonkeyPatch, steps: _Steps
) -> None:
    """A follow-up of the batch failed after its commit: what it stored is not known, and
    the same failure of a published batch runs no later step either."""
    _batch(monkeypatch, raises=PublicationPending())
    with pytest.raises(PublicationPending):
        await handler.handle_memory_set_from_messages(_request())
    assert steps.ran == []


async def test_a_labelled_call_writes_its_entries_alone_past_a_pending_batch(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
) -> None:
    async def batch(input: Any, **_: Any) -> Any:
        rows = [_BulkSetResult(memory_key=e.memory_key, version=1) for e in input.entries]
        raise _pending(MemoryBulkSetOutput(written=rows))

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    body = _input(
        {"memory_key": "plain", "value": "one"},
        {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
    )
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.write_labelled(body, op="memory.set_from_messages")
    out, found = told.value.answer
    assert [b.memory_key for b in calls.alone] == ["labelled"]
    assert [(r.memory_key, r.version) for r in out.written] == [("plain", 1), ("labelled", 2)]
    assert len(found) == 2


async def test_an_entry_alone_that_fails_leaves_the_pending_batchs_refusal(
    monkeypatch: pytest.MonkeyPatch,
    calls: Any,  # noqa: F811
) -> None:
    """The caller is told that the batch committed, not the later entry's error."""

    async def batch(_input: Any, **_: Any) -> Any:
        raise _pending(MemoryBulkSetOutput(written=[_BulkSetResult(memory_key="plain", version=1)]))

    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    calls.raises["labelled"] = RuntimeError("down")
    body = _input(
        {"memory_key": "plain", "value": "one"},
        {"memory_key": "labelled", "value": "two", "labels": ["r1"]},
    )
    with pytest.raises(PublicationPending) as told:
        await bulk_labels.write_labelled(body, op="memory.set_from_messages")
    assert told.value.answer is None


async def test_a_pending_batch_carries_its_answer_and_sends_none_of_it(
    monkeypatch: pytest.MonkeyPatch,
    wire: Any,  # noqa: F811
) -> None:
    wire(_StubCH([]))
    refusal = PublicationPending()

    async def insert(_ch: Any, state: Any) -> None:
        state.unpublished = refusal

    monkeypatch.setattr(bulk_set, "_bulk_insert", insert)
    with pytest.raises(PublicationPending) as told:
        await bulk_set.handle_memory_bulk_set(_locks_input("k1"))
    assert told.value is refusal
    assert [r.memory_key for r in refusal.answer.written] == ["k1"]
    assert refusal.to_detail() == PublicationPending().to_detail()

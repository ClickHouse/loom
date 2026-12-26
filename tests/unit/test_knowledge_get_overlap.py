"""knowledge.get reads, on ClickHouse, the namespace's own document beside the mirrors' plan:
a get that sent them one after the other would wait for each in turn."""

from __future__ import annotations

import asyncio
import gc
import weakref
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.core import request_work
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads, source_access
from server.knowledge.store import documents

URI = "docs/runbook.md"


def _row() -> documents.DocumentRow:
    return documents.DocumentRow(
        org="acme",
        namespace="team",
        source_uri=URI,
        doc_id="22222222-2222-4222-8222-222222222222",
        content="Check the gauge, then the valve.",
        title="Runbook",
        version=10,
        revision=3,
        content_sha256="a" * 64,
        ingested_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


def _get() -> KnowledgeGetInput:
    return KnowledgeGetInput(org="acme", namespace="team", source_uri=URI)


async def _meet(mine: asyncio.Event, other: asyncio.Event) -> None:
    """Mark `mine` started and wait until `other` has started too."""
    mine.set()
    await asyncio.wait_for(other.wait(), 10)


async def test_the_own_document_is_read_beside_the_mirrors_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each read waits until the other has started."""
    plan_started, own_started = asyncio.Event(), asyncio.Event()

    async def prepare(*_: Any, **__: Any) -> Any:
        await _meet(plan_started, own_started)
        return SimpleNamespace(marked=False)

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        await _meet(own_started, plan_started)
        return _row()

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
    out = await document_reads.handle_knowledge_get(_get())
    assert out.found
    assert out.content == "Check the gauge, then the valve."


async def test_a_found_own_document_still_waits_for_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan may mark the call mirrored after the own read found the document."""
    own_read, plan_done = asyncio.Event(), asyncio.Event()
    bag = request_work.RequestWork()

    async def prepare(*_: Any, **__: Any) -> Any:
        await asyncio.wait_for(plan_done.wait(), 10)
        request_work.mark_mirrored()
        return SimpleNamespace(marked=True)

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        own_read.set()
        return _row()

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
    with request_work.bind(bag):
        get = asyncio.create_task(document_reads.handle_knowledge_get(_get()))
    await asyncio.wait_for(own_read.wait(), 10)
    done, _ = await asyncio.wait({get}, timeout=0.2)
    assert not done
    plan_done.set()
    out = await asyncio.wait_for(get, 10)
    assert out.found
    assert bag.mirror_marked


async def test_under_the_postgres_authority_the_own_document_is_read_after_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There the own read waits for the plan, so the two never hold connections of the
    smaller pool (`pg_pool_max_size`) at once."""
    order: list[str] = []

    async def prepare(*_: Any, **__: Any) -> Any:
        order.append("plan started")
        await asyncio.sleep(0)  # an own read started beside the plan would start here
        order.append("plan read")
        return SimpleNamespace(marked=False)

    async def ordinary_get_row(*_: Any) -> documents.DocumentRow:
        order.append("own document read")
        return _row()

    monkeypatch.setattr(document_reads, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(document_reads, "_ordinary_get_row", ordinary_get_row)
    out = await document_reads.handle_knowledge_get(_get())
    assert out.found
    assert order == ["plan started", "plan read", "own document read"]


async def test_a_get_cancelled_after_its_own_read_failed_retrieves_that_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A get cancelled during the plan (a deadline, a caller that went away) retrieves the
    own read's earlier error, so asyncio never reports it as unretrieved."""
    own_failed = asyncio.Event()
    own: list[weakref.ref[asyncio.Task[Any]]] = []

    async def prepare(*_: Any, **__: Any) -> Any:
        await asyncio.Event().wait()

    async def ordinary_get_row(*_: Any) -> documents.DocumentRow:
        own.append(weakref.ref(cast(asyncio.Task[Any], asyncio.current_task())))
        own_failed.set()
        raise RuntimeError("the own read failed")

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(document_reads, "_ordinary_get_row", ordinary_get_row)
    unretrieved: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    gc.collect()  # what earlier tests left is reported before the handler is set
    loop.set_exception_handler(lambda _, context: unretrieved.append(context))
    try:
        get = asyncio.create_task(document_reads.handle_knowledge_get(_get()))
        await asyncio.wait_for(own_failed.wait(), 10)
        get.cancel()
        with pytest.raises(asyncio.CancelledError):
            await get
        # The CancelledError this step caught keeps the get's frame, and with it the own
        # read's task, alive until the step ends.
        await asyncio.sleep(0)
        gc.collect()  # a task whose error nobody retrieved reports it when collected
    finally:
        loop.set_exception_handler(previous)
    assert not [c for c in unretrieved if "the own read failed" in str(c.get("exception"))]
    assert own[0]() is None  # collected, so an unretrieved error would have been reported


async def test_a_get_cancelled_during_the_plan_cancels_the_own_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_started = asyncio.Event()
    cancelled: list[str] = []

    async def prepare(*_: Any, **__: Any) -> Any:
        await asyncio.Event().wait()

    async def get_one(*_: Any, **__: Any) -> Any:
        own_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("own document read")
            raise

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
    get = asyncio.create_task(document_reads.handle_knowledge_get(_get()))
    await asyncio.wait_for(own_started.wait(), 10)
    get.cancel()
    with pytest.raises(asyncio.CancelledError):
        await get
    assert cancelled == ["own document read"]

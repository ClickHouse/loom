"""knowledge.get reads the document's legal holds beside the reads that fill its answer and,
on ClickHouse, the namespace's own document beside the mirrors' plan: a get that sent them
one after another would wait for each in turn."""

from __future__ import annotations

import asyncio
import gc
import weakref
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import (
    discussion_hits,
    document_reads,
    legal_holds,
    source_access,
    source_documents,
)
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.store import documents
from server.observability import degradations
from server.operations.base import Role

URI = "docs/runbook.md"


def _row(**fields: Any) -> documents.DocumentRow:
    defaults = {
        "org": "acme",
        "namespace": "team",
        "source_uri": URI,
        "doc_id": "22222222-2222-4222-8222-222222222222",
        "content": "Check the gauge, then the valve.",
        "title": "Runbook",
        "version": 10,
        "revision": 3,
        "content_sha256": "a" * 64,
        "ingested_at": datetime(2025, 1, 1, tzinfo=UTC),
    }
    return documents.DocumentRow(**(defaults | fields))


def _get() -> KnowledgeGetInput:
    return KnowledgeGetInput(org="acme", namespace="team", source_uri=URI)


async def _meet(mine: asyncio.Event, other: asyncio.Event) -> None:
    """Mark `mine` started and wait until `other` has started too."""
    mine.set()
    await asyncio.wait_for(other.wait(), 10)


async def _plan(*_: Any, **__: Any) -> Any:
    """A mirrors' plan that marks no mirror."""
    return SimpleNamespace(marked=False)


async def _own_row(*_: Any, **__: Any) -> documents.DocumentRow:
    return _row()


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


async def test_under_the_postgres_authority_the_own_document_is_read_after_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both reads take a pooled connection there, so a get holds one at a time."""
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

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        own.append(weakref.ref(cast(asyncio.Task[Any], asyncio.current_task())))
        own_failed.set()
        raise RuntimeError("the own read failed")

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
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
    assert own[0]() is None  # collected, so an error nobody retrieved was reported
    assert not [c for c in unretrieved if "the own read failed" in str(c.get("exception"))]


async def test_a_get_cancelled_during_the_plan_cancels_the_own_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own_started = asyncio.Event()
    cancelled: list[str] = []

    async def prepare(*_: Any, **__: Any) -> Any:
        await asyncio.Event().wait()

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        own_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("own document read")
            raise
        return _row()

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
    get = asyncio.create_task(document_reads.handle_knowledge_get(_get()))
    await asyncio.wait_for(own_started.wait(), 10)
    get.cancel()
    with pytest.raises(asyncio.CancelledError):
        await get
    assert cancelled == ["own document read"]


async def test_the_legal_holds_are_read_beside_the_answers_other_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The holds read and the discussion read each wait until the other has started, and
    the answer still carries the hold fields an admin of the namespace reads."""
    holds_started, discussion_started = asyncio.Event(), asyncio.Event()
    asked: list[list[str]] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(list(namespaces))
        await _meet(holds_started, discussion_started)
        return {"team": HeldSet(sources={}, docs={URI: (9,)})}

    async def discussion(*_: Any) -> tuple[None, None]:
        await _meet(discussion_started, holds_started)
        return None, None

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", _own_row)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    monkeypatch.setattr(document_reads, "_discussion", discussion)
    out = await document_reads.handle_knowledge_get(_get())
    assert asked == [["team"]]
    assert (out.on_hold, out.hold_ids) == (True, ["H-9"])


async def test_a_failed_read_of_the_answer_cancels_the_legal_holds_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holds_started = asyncio.Event()
    cancelled: list[str] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        holds_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append("legal holds read")
            raise
        return {}

    async def discussion(*_: Any) -> tuple[None, None]:
        await asyncio.wait_for(holds_started.wait(), 10)
        raise RuntimeError("the discussion read failed")

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", _own_row)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    monkeypatch.setattr(document_reads, "_discussion", discussion)
    with pytest.raises(RuntimeError, match="the discussion read failed"):
        await document_reads.handle_knowledge_get(_get())
    await asyncio.sleep(0)  # the cancellation is delivered on the read's next step
    assert cancelled == ["legal holds read"]


async def test_a_failed_admin_check_of_the_legal_holds_is_the_get_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row_reach = legal_holds.authz.row_reach

    async def failing_admin_check(
        org: str, namespace: str, required_role: Role = Role.VIEWER
    ) -> bool | None:
        if required_role is Role.ADMIN:
            raise RuntimeError("the admin check failed")
        return await row_reach(org, namespace, required_role)

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", _own_row)
    monkeypatch.setattr(legal_holds.authz, "row_reach", failing_admin_check)
    with pytest.raises(RuntimeError, match="the admin check failed"):
        await document_reads.handle_knowledge_get(_get())


async def test_a_failed_legal_holds_read_is_noted_and_leaves_the_hold_fields_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The note made in the holds task reaches the request's notes."""

    async def unread(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the holds read failed")

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", _own_row)
    monkeypatch.setattr(legal_holds.store, "active_rows_in", unread)
    degradations.begin()  # the request's notes, bound as the transport binds them
    out = await document_reads.handle_knowledge_get(_get())
    assert (out.on_hold, out.hold_ids) == (None, None)
    assert "knowledge: hold_fields_unread" in degradations.current()


async def test_a_stale_turns_cursor_is_refused_before_the_legal_holds_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(namespaces)
        return {}

    def turns_start(*_: Any) -> int:
        raise ValueError("stale turns cursor")

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", _own_row)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    monkeypatch.setattr(discussion_hits, "turns_start", turns_start)
    with pytest.raises(ValueError, match="stale turns cursor"):
        await document_reads.handle_knowledge_get(_get())
    assert asked == []


async def test_an_address_the_namespace_holds_nothing_at_reads_no_legal_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(namespaces)
        return {}

    async def get_one(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(source_access, "prepare", _plan)
    monkeypatch.setattr(documents, "get_one", get_one)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    out = await document_reads.handle_knowledge_get(_get())
    assert not out.found
    assert asked == []


async def test_a_mirrored_copy_reads_no_legal_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A copy is held by none, so an admin's get of one leaves the hold fields unset."""
    asked: list[Any] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(namespaces)
        return {"team": HeldSet(sources={}, docs={URI: (9,)})}

    async def get_one(*_: Any, **__: Any) -> None:
        return None

    copy = _row(namespace="acl-" + "1" * 24, source_uri="gdrive:file#a1", revision=0)
    checked = source_documents.CheckedDocument(Admitted("team", {}, {}), copy)
    served: list[str] = []

    async def mirrored_copy(*_: Any, **__: Any) -> source_documents.CheckedDocument:
        served.append(copy.source_uri)
        return checked

    async def plan(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(marked=True)

    monkeypatch.setattr(source_access, "prepare", plan)
    monkeypatch.setattr(documents, "get_one", get_one)
    monkeypatch.setattr(source_documents, "get", mirrored_copy)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    out = await document_reads.handle_knowledge_get(_get())
    assert out.found and served == ["gdrive:file#a1"]
    assert asked == []
    assert (out.on_hold, out.hold_ids) == (None, None)

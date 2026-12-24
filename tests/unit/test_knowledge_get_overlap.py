"""knowledge.get reads the namespace's own document beside the mirrors' plan, and the
document's legal holds beside the reads that fill its answer: a get that sent them one after
another would wait for each in turn."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads, legal_holds, source_access
from server.knowledge.domain.legal_holds import HeldSet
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


def _both_started(first: asyncio.Event, second: asyncio.Event) -> Any:
    """A wait that marks `first` started and returns once `second` has started too."""

    async def wait() -> None:
        first.set()
        await asyncio.wait_for(second.wait(), 1)

    return wait


async def test_the_own_document_is_read_beside_the_mirrors_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each read waits until the other has started."""
    plan_started, own_started = asyncio.Event(), asyncio.Event()
    wait_for_own = _both_started(plan_started, own_started)
    wait_for_plan = _both_started(own_started, plan_started)

    async def prepare(*_: Any, **__: Any) -> Any:
        await wait_for_own()
        return SimpleNamespace(marked=False)

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        await wait_for_plan()
        return _row()

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(documents, "get_one", get_one)
    out = await document_reads.handle_knowledge_get(_get())
    assert out.found and out.content == "Check the gauge, then the valve."


async def test_the_legal_holds_are_read_beside_the_answers_other_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The holds read and the discussion read each wait until the other has started, and
    the answer still carries the hold fields an admin of the namespace reads."""
    holds_started, discussion_started = asyncio.Event(), asyncio.Event()
    wait_for_discussion = _both_started(holds_started, discussion_started)
    wait_for_holds = _both_started(discussion_started, holds_started)
    asked: list[list[str]] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(list(namespaces))
        await wait_for_discussion()
        return {"team": HeldSet(sources={}, docs={URI: (9,)})}

    async def discussion(*_: Any) -> tuple[None, None]:
        await wait_for_holds()
        return None, None

    async def get_one(*_: Any, **__: Any) -> documents.DocumentRow:
        return _row()

    monkeypatch.setattr(
        source_access, "prepare", lambda *_, **__: asyncio.sleep(0, SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", get_one)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    monkeypatch.setattr(document_reads, "_discussion", discussion)
    out = await document_reads.handle_knowledge_get(_get())
    assert asked == [["team"]]
    assert (out.on_hold, out.hold_ids) == (True, ["H-9"])


async def test_an_address_the_namespace_holds_nothing_at_reads_no_legal_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def admin_held_sets(org: str, namespaces: Any) -> dict[str, HeldSet]:
        asked.append(namespaces)
        return {}

    async def get_one(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(
        source_access, "prepare", lambda *_, **__: asyncio.sleep(0, SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", get_one)
    monkeypatch.setattr(legal_holds, "admin_held_sets", admin_held_sets)
    out = await document_reads.handle_knowledge_get(_get())
    assert not out.found and asked == []

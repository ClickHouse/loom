"""A source's sync and its retirements keep every document a legal hold covers.

A retirement deletes through `knowledge.delete` or `knowledge.bulk_delete`, which refuse a
held document; the sync reads the held set once per call so a held document is skipped
before anything else is asked of it, and unread holds retire nothing.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.errors import LegalHoldError
from server.knowledge.app import legal_holds, source_retirements, source_sync
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_retirements as queue

ORG, NS = "acme", "eng"


def _source() -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=NS, name="weekly", kind="slack", source_id="id-weekly"
    )


def _pass(left: int = 100) -> source_sync.Pass:
    now = time.monotonic()
    return source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=left)


class _Deletes:
    """`knowledge.delete` refusing the held addresses as the op and the store's backstop do."""

    def __init__(self, held: set[str]) -> None:
        self.held = held
        self.deleted: list[str] = []

    async def __call__(self, input: Any, *, review_route: str = "") -> Any:
        if input.source_uri in self.held:
            raise LegalHoldError("A namespace admin has preserved this document.")
        self.deleted.append(input.source_uri)
        return type("Out", (), {"deleted": True})()


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source's store reads and writes, held set `held` (None: unreadable)."""
    state: dict[str, Any] = {"held": HeldSet({}, {}), "gone_asked": [], "inserted": []}

    async def held_set(org: str, namespace: str) -> HeldSet:
        if state["held"] is None:
            raise HoldsUnreadable("ReadTimeout")
        return state["held"]

    async def free(src: KnowledgeSource, uri: str) -> bool:
        return True

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(source_sync, "_free", free)
    monkeypatch.setattr(source_sync.audit, "emit", nothing)
    monkeypatch.setattr(source_sync, "require_current", nothing)
    return state


def _held_on(*uris: str) -> HeldSet:
    return HeldSet({}, {u: (7,) for u in uris})


def test_retiring_a_held_document_keeps_it(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes = _Deletes({"kb://eng/a.md"})
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    assert asyncio.run(source_sync.retire(_source(), "kb://eng/a.md")) is False
    assert deletes.deleted == []


def _retire_all_world(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch, uris: list[str]
) -> _Deletes:
    deletes = _Deletes(set())
    left = list(uris)

    async def latest(*a: Any, **k: Any) -> None:
        return None

    async def documents(*a: Any, **k: Any) -> list[dict[str, Any]]:
        return [{"source_uri": u, "tags": ["source:weekly"]} for u in uris]

    async def count(*a: Any, **k: Any) -> int:
        return len([u for u in left if u not in deletes.deleted])

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    monkeypatch.setattr(source_sync.store, "latest_source", latest)
    monkeypatch.setattr(source_sync.store, "source_documents", documents)
    monkeypatch.setattr(source_sync.store, "count_documents", count)
    return deletes


def test_a_removed_sources_held_documents_stay_and_it_stays_pending(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = [f"kb://eng/{n}.md" for n in "abcde"]
    deletes = _retire_all_world(sync, monkeypatch, uris)
    sync["held"] = _held_on(uris[1], uris[3])
    cleared: list[Any] = []

    async def insert_source(src: Any) -> None:
        cleared.append(src)

    monkeypatch.setattr(source_sync.store, "insert_source", insert_source)
    result = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(), result))
    assert result.retired == 3
    assert deletes.deleted == [uris[0], uris[2], uris[4]]
    assert cleared == []  # two documents remain, so pending_delete is not cleared


def test_unread_holds_retire_nothing_of_a_removed_source(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes = _retire_all_world(sync, monkeypatch, ["kb://eng/a.md"])
    sync["held"] = None
    result = source_sync.PassResult()
    asyncio.run(source_sync._retire_all(_source(), _pass(), result))
    assert (result.retired, deletes.deleted) == (0, [])


def _absent_world(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> tuple[_Deletes, list[str]]:
    deletes = _Deletes(set())
    asked: list[str] = []

    async def revisions(*a: Any, **k: Any) -> list[dict[str, str]]:
        return [
            {"source_uri": "kb://eng/held.md", "file_id": "f-held"},
            {"source_uri": "kb://eng/free.md", "file_id": "f-free"},
        ]

    monkeypatch.setattr(source_sync.writes, "handle_knowledge_delete", deletes)
    monkeypatch.setattr(source_sync.store, "source_revisions", revisions)
    return deletes, asked


def test_a_held_document_missing_from_the_listing_is_never_looked_up(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = _held_on("kb://eng/held.md")

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    turn = source_sync.TurnResult()
    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), turn))
    assert asked == ["f-free"]
    assert deletes.deleted == ["kb://eng/free.md"]
    assert turn.removed == 1


def test_a_document_held_by_another_source_tag_is_never_looked_up(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hold on another source covers a document by its head's tags, which the
    listing's rows do not carry: they are read once, for every absent document."""
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = HeldSet({"board": (9,)}, {})
    heads: list[list[str]] = []

    async def source_tags_of(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
        heads.append(list(uris))
        names = {"kb://eng/held.md": {"weekly", "board"}, "kb://eng/free.md": {"weekly"}}
        return {u: (frozenset(names[u]), "") for u in uris}

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), source_sync.TurnResult()))
    assert heads == [["kb://eng/held.md", "kb://eng/free.md"]]
    assert (asked, deletes.deleted) == (["f-free"], ["kb://eng/free.md"])


def test_unread_holds_retire_nothing_absent_from_the_listing(
    sync: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes, asked = _absent_world(sync, monkeypatch)
    sync["held"] = None

    async def gone(file_id: str) -> bool:
        asked.append(file_id)
        return True

    asyncio.run(source_sync.retire_absent(_source(), {}, gone, _pass(), source_sync.TurnResult()))
    assert (asked, deletes.deleted) == ([], [])


def _retirement() -> queue.Retirement:
    return queue.Retirement(
        org=ORG, namespace=NS, name="weekly", source_id="id-weekly", kind="slack", home=NS
    )


@pytest.mark.parametrize("unreadable", [False, True], ids=["held", "unreadable"])
def test_retire_listed_deletes_only_what_no_hold_covers(
    monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    sent: list[list[str]] = []

    async def held_documents(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, ...]]:
        if unreadable:
            raise HoldsUnreadable("ReadTimeout")
        return {"kb://eng/b.md": (7,)}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        sent.append(list(input.source_uris))

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", nothing)
    uris = ["kb://eng/a.md", "kb://eng/b.md", "kb://eng/c.md"]
    asyncio.run(source_retirements.retire_listed(_retirement(), uris))
    assert sent == ([] if unreadable else [["kb://eng/a.md", "kb://eng/c.md"]])


def test_retire_listed_keeps_every_copy_when_a_hold_lands_after_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audited: list[Any] = []

    async def held_documents(*a: Any, **k: Any) -> dict[str, tuple[int, ...]]:
        return {}

    async def bulk_delete(input: Any, *, review_route: str = "") -> None:
        raise LegalHoldError("held", held=list(input.source_uris)[:1], held_count=1)

    async def emit(*a: Any, **k: Any) -> None:
        audited.append(a)

    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(source_retirements.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(source_retirements.audit, "emit", emit)
    asyncio.run(source_retirements.retire_listed(_retirement(), ["kb://eng/a.md"]))
    assert audited == []

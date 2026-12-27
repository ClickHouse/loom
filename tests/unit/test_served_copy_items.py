"""A read that serves a mirrored copy records the copy as a served item, by the mirror and
the address that store it, so a write after the read is attributed to that copy
(`request_work.note_served_item`). A search hit and a stack entry name the copy by its
original's namespace and address, under which their receipt is still noted; a get reads
the mirror row itself. A served original records no item, and neither does a get that
only checks a copy."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import request_work
from server.core.label_scope import ItemRef
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import document_reads, source_access, source_documents
from server.knowledge.app.knowledge_search import _as_search_hits
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import Admitted
from server.knowledge.app.source_ranking import rank
from server.knowledge.app.source_search import Hydrated
from server.knowledge.store import documents
from server.knowledge.store import source_documents as document_store
from server.memory.app import read_receipts, stack
from server.memory.domain.read_receipts import DOCUMENT
from tests.unit.fusion_fake import DEFAULT_FUSION

ORG, NS = "acme", "team"
MIRROR = "acl-" + "1" * 24
SID = "11111111-1111-4111-8111-111111111111"
PUBLIC = "gdrive:handbook"
STORED = f"{PUBLIC}#{SID}"


@contextmanager
def _noting() -> Iterator[dict[Any, Any]]:
    """An open set of read-receipt notes, as a receipted op holds while it runs."""
    notes: dict[Any, Any] = {}
    token = read_receipts._notes.set(read_receipts._Bag(notes))
    try:
        yield notes
    finally:
        read_receipts._notes.reset(token)


def _ranked_copy() -> ChunkHit:
    """The copy at `STORED` in `MIRROR` as the search ranks it: renamed to the namespace
    and address its readers name, its mirror row kept in `stored_at`."""
    candidate = {
        "namespace": MIRROR,
        "source_uri": STORED,
        "chunk_idx": 0,
        "doc_version": 10,
        "revision": 2,
        "distance": 0.1,
        "lexical": 0.0,
        "matched": [],
    }
    row = {"content": "ten days carry over", "chunk_metadata": json.dumps({"revision": 2})}
    hydrated = Hydrated(Admitted(NS, candidate, {"version": 10}), row)
    [ranked] = rank(
        {},
        {"semantic": [hydrated]},
        legs=("semantic",),
        fallback=[],
        top_k=1,
        fusion=DEFAULT_FUSION,
    )
    assert ranked.mirrored and ranked.chunk.stored_at == (MIRROR, STORED)
    return ranked.chunk


def _original() -> ChunkHit:
    return ChunkHit(NS, "kb://leave.md", 0, "leave policy", [], 0.2, revision=4)


def test_a_search_hit_of_a_copy_records_its_item_and_its_receipt_under_the_original() -> None:
    """knowledge.search, and every read whose hits `_as_search_hits` builds (the passages
    of context.pack and memory.ask, a parked page)."""
    with request_work.collect_served() as served, _noting() as notes:
        [hit] = _as_search_hits([(NS, [_ranked_copy()])])
    assert (hit.namespace, hit.source_uri) == (NS, PUBLIC)
    assert served.items == {ItemRef(MIRROR, STORED)}
    assert served.namespaces == {NS} and list(notes) == [(DOCUMENT, NS, PUBLIC)]


def test_a_search_that_serves_an_original_records_no_item() -> None:
    with request_work.collect_served() as served:
        _as_search_hits([(NS, [_original()])])
    assert served.items == set() and served.namespaces == {NS}


def test_a_stack_entry_of_a_copy_records_its_item_and_its_receipt_under_the_original() -> None:
    """memory.stack, and the memory stack of context.pack: the knowledge its own search
    ranked is rendered here."""
    with request_work.collect_served() as served, _noting() as notes:
        out = stack._render(stack._StackFill(budget=100), [_ranked_copy(), _original()])
    assert [e.memory_key for e in out.entries] == [PUBLIC, "kb://leave.md"]
    assert served.items == {ItemRef(MIRROR, STORED)}
    assert set(notes) == {(DOCUMENT, NS, PUBLIC), (DOCUMENT, NS, "kb://leave.md")}


def _plan() -> Any:
    """A read plan whose one mirror holds a copy of the team's document at `PUBLIC` that
    the reader's list admits."""
    candidate = {"namespace": MIRROR, "source_uri": STORED}
    document = {**candidate, "version": 10, "revision": 2, "ingested_at": datetime(2026, 1, 1)}
    return SimpleNamespace(
        org=ORG,
        failed=False,
        unread=False,
        current=lambda _item: True,
        discovery_sources={(MIRROR, SID): NS},
        check=AsyncMock(return_value=[Admitted(NS, candidate, document)]),
    )


@pytest.fixture
def mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    """The copy's row, read as `source_documents.get` reads it."""
    row = SimpleNamespace(
        org=ORG, namespace=MIRROR, source_uri=STORED, version=10, revision=2, content="text"
    )

    async def discovered(plan: Any, pairs: Any) -> list[dict[str, Any]]:
        return [{"namespace": MIRROR, "source_uri": STORED}]

    monkeypatch.setattr(source_documents, "_discover", discovered)
    monkeypatch.setattr(document_store, "contents", AsyncMock(return_value=row))


@pytest.mark.usefixtures("mirror")
@pytest.mark.parametrize(("serves", "items"), [(True, {ItemRef(MIRROR, STORED)}), (False, set())])
async def test_a_get_records_the_copy_it_serves_and_a_check_of_it_none(
    serves: bool, items: set[ItemRef]
) -> None:
    """knowledge.get, knowledge.outline, a download and a synthesis's corpus serve the copy
    a get reads; a write's label and a report's target only check it."""
    with request_work.collect_served() as served:
        checked = await source_documents.get(_plan(), NS, PUBLIC, serves=serves)
    assert checked is not None and checked.row.namespace == MIRROR
    assert served.items == items and served.namespaces == {MIRROR}


async def test_a_get_of_the_namespaces_own_document_records_no_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = documents.DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=PUBLIC,
        doc_id="22222222-2222-4222-8222-222222222222",
        content="the team's own text",
        title="Handbook",
        version=10,
        revision=2,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=True))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=own))
    mirrored = AsyncMock()
    monkeypatch.setattr(source_documents, "get", mirrored)
    with request_work.collect_served() as served:
        got = await document_reads.handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=NS, source_uri=PUBLIC)
        )
    assert got.found and got.content == "the team's own text"
    mirrored.assert_not_awaited()
    assert served.items == set() and served.namespaces == {NS}

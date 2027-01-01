"""A read that serves a mirrored copy records the copy as a served item, by the mirror and
the address that store it, so a write after the read is attributed to that copy
(`request_work.note_served_item`). A search hit and a stack entry name the copy by its
original's namespace and address, under which their receipt is still noted; a get reads
the mirror row itself. A served original records no item, a get that only checks a copy
notes nothing, and a write that cites a copy reads the copy's head without noting its
mirror, so its run stays free for the next one."""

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
from server.knowledge.app import copy_freshness, document_reads, source_access, source_documents
from server.knowledge.app.knowledge_search import _as_search_hits
from server.knowledge.app.search import ChunkHit
from server.knowledge.app.source_access import Admitted
from server.knowledge.app.source_ranking import rank
from server.knowledge.app.source_search import Hydrated
from server.knowledge.store import documents
from server.knowledge.store import source_documents as document_store
from server.memory.app import read_receipts, run_reads, stack
from server.memory.domain import labels as rules
from server.memory.domain.read_receipts import DOCUMENT
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.fusion_fake import DEFAULT_FUSION
from tests.unit.test_run_reads_items import store as store  # the fixture
from tests.unit.test_run_reads_record import _CH, _person, _record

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
        marked=True,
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
        org=ORG,
        namespace=MIRROR,
        source_uri=STORED,
        version=10,
        revision=2,
        content="text",
        label_set_id=None,
        input_namespaces=[],
        reach_removed=[],
    )

    async def discovered(plan: Any, pairs: Any) -> list[dict[str, Any]]:
        return [{"namespace": MIRROR, "source_uri": STORED}]

    monkeypatch.setattr(source_documents, "_discover", discovered)
    monkeypatch.setattr(document_store, "contents", AsyncMock(return_value=row))


@pytest.mark.usefixtures("mirror")
async def test_a_get_records_the_copy_it_serves_and_its_mirror() -> None:
    """knowledge.get, knowledge.outline and knowledge.synthesize's corpus serve the copy a
    get reads; the answer names only the original, so its mirror is noted too."""
    with request_work.collect_served() as served:
        checked = await source_documents.get(_plan(), NS, PUBLIC)
    assert checked is not None and checked.row.namespace == MIRROR
    assert served.items == {ItemRef(MIRROR, STORED)} and served.namespaces == {MIRROR}


@pytest.mark.usefixtures("mirror")
async def test_a_get_that_only_checks_a_copy_notes_nothing() -> None:
    """A report's target reads a copy's revision and hash, and serves none of its text."""
    with request_work.collect_served() as served:
        checked = await source_documents.get(_plan(), NS, PUBLIC, serves=False)
    assert checked is not None and checked.row.namespace == MIRROR
    assert served == request_work.Served()


@pytest.mark.usefixtures("mirror")
async def test_a_write_that_cites_a_copy_leaves_its_run_free_for_the_next_write(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write's label reads the copy it cites (`readable_heads`), and the write's reply
    records only its target under the run. Had the check noted the mirror, the run's record
    would hold a mirror read with no item of it, which answers every later write of the
    run 503 `derivation_pending` (`mirror_without_items`)."""

    async def head_reach(org: str, namespace: str, uris: list[str]) -> dict[str, Any]:
        # The team holds no document at the address; its mirror holds the copy's head.
        label: dict[str, Any] = {"label_set_id": 0, "input_namespaces": [], "reach_removed": []}
        copy = {"namespace": MIRROR, "source_uri": STORED, "revision": 2, **label}
        return {STORED: copy} if (namespace, uris) == (MIRROR, [STORED]) else {}

    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=_plan()))
    monkeypatch.setattr(
        copy_freshness, "withheld_for", AsyncMock(return_value=copy_freshness.Withheld())
    )
    monkeypatch.setattr(documents, "head_reach", head_reach)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-1")
    store.begin = [{"family": "ana@example.com", "first_read_at": run_reads.naive_utc_now()}]
    with request_work.collect_served() as served:
        [head] = await document_reads.readable_heads(ORG, NS, [PUBLIC])
    await _record(_person(), served, NS, op=OPERATIONS_BY_NAME["memory.set"])
    rows = [{**r, "first_at": r["first_read_at"]} for r in store.rows()]
    store.levels["run:r-1"] = [r for r in rows if r["run_key"] == "run:r-1"]
    run = await run_reads.label_reads(ORG, "run:r-1")
    ev = rules.item_evidence(
        run.items,
        run.mirror_reads,
        lost=run.items_lost,
        writer_key="",
        context=None,
        recorded=True,
        # No token run read, and every read made while items are recorded.
        token_reads=(),
        unrecorded_until=datetime.min,
        since=run_reads.window_start(),
    )
    assert (ev.mirror_without_items, ev.incomplete) == ((), False)
    assert head["namespace"] == MIRROR and run.entries == {f"{NS}#0"}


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

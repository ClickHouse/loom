"""A document removal's governance record under the ClickHouse authority with a journal
store: the document store writes it after its own refusals and right before its first
write, so a tombstone the store refuses leaves no record (`documents.insert_many`,
`governance_journal.record_pending`)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import ErasureUnfinished, HoldsUnreadableError, LegalHoldError
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import move, writes
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.store import chunks, documents, erasure_hold
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import DocumentRow
from server.settings import settings

ORG, NS, URI = "acme", "ns", "doc://a.md"
NOTHING_HELD = HeldSet(sources={}, docs={})


class _Wrote(Exception):
    """Raised by the first write once it is logged: what follows is not under test."""


def _doc() -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        doc_id="00000000-0000-0000-0000-0000000000d1",
        title="A",
        content="text",
        content_sha256="sha",
        version=10,
        user_id="u1",
        ingested_at=datetime(2026, 1, 1),
    )


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """The outbox's rows and the store's first write, in the order they ran, under the
    ClickHouse authority with a journal store in the document bucket."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    ran: list[tuple[str, Any]] = []

    async def insert_ch(rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        ran.append(("record", [dict(r) for r in rows]))

    async def publish(rows: Any, **kw: Any) -> None:
        ran.append(("write", [r["source_uri"] for r in rows]))
        raise _Wrote

    async def no_tags(*a: Any, **kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr(documents, "publish", publish)
    monkeypatch.setattr(holds_store, "source_tags_of", no_tags)
    return ran


def _holds(monkeypatch: pytest.MonkeyPatch, refusal: str) -> None:
    """The holds the document store reads at the tombstone: none, a hold on the address
    placed since the caller's check, or a read that fails."""

    async def active_held_set(org: str, namespace: str, **kw: Any) -> HeldSet:
        if refusal == "unreadable":
            raise RuntimeError("holds unread")
        return HeldSet(sources={}, docs={URI: (1,)}) if refusal == "held since" else NOTHING_HELD

    monkeypatch.setattr(holds_store, "active_held_set", active_held_set)


async def _delete_unserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """`knowledge.delete`'s removal of a document its caller is not served (the labelled
    document write's removal of a hidden head takes the same path)."""

    async def held_set(org: str, namespace: str) -> HeldSet:
        return NOTHING_HELD  # the caller's check, before the removal

    async def one_chunk(*a: Any, **kw: Any) -> int:
        return 1

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    monkeypatch.setattr(chunks, "count_active_for_doc", one_chunk)
    await writes._remove_document(ORG, _doc(), datetime(2026, 1, 2))


async def _bulk_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    async def counts(*a: Any, **kw: Any) -> dict[str, int]:
        return {URI: 1}

    monkeypatch.setattr(chunks, "count_active_by_uri", counts)
    doc = _doc()
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[URI])
    async with writes._removal("knowledge.bulk_delete", ORG, NS, [URI]):
        await writes._bulk_delete_judged(body, [URI], [doc], [doc])


async def _move_source(monkeypatch: pytest.MonkeyPatch) -> None:
    await move._delete_source(_doc())


PATHS: dict[str, Callable[[pytest.MonkeyPatch], Awaitable[None]]] = {
    "knowledge.delete": _delete_unserved,
    "knowledge.bulk_delete": _bulk_delete,
    "knowledge.move.source": _move_source,
}
REFUSALS = {"held since": LegalHoldError, "unreadable": HoldsUnreadableError}


@pytest.mark.parametrize("refusal", list(REFUSALS))
@pytest.mark.parametrize("path", list(PATHS))
async def test_a_tombstone_the_store_refuses_leaves_no_record(
    log: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch, path: str, refusal: str
) -> None:
    """Fails when a document removal whose tombstone the store refused (a hold placed since
    the caller's check, or holds it could not read) leaves a governance record: the
    document stays, and a record would list its removal for a restore to make again."""
    _holds(monkeypatch, refusal)
    with pytest.raises(REFUSALS[refusal]):
        await PATHS[path](monkeypatch)
    assert log == []


class _ErasureSince:
    """The ClickHouse ledger, where an unfinished erasure of the namespace is recorded once
    the document store has begun the tombstone's checks (`open`): after any read of the
    caller's, so only the store's own read finds it."""

    def __init__(self) -> None:
        self.open = False
        self.reads = 0

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
        self.reads += 1
        return [{"scope_type": "namespace", "scope_value": NS}] if self.open else []


# The ledger reads of each path: a delete's and a bulk delete's before the removal begins,
# then the store's; the move's source delete reads it in the store alone.
LEDGER_READS = {"knowledge.delete": 2, "knowledge.bulk_delete": 2, "knowledge.move.source": 1}


@pytest.mark.erasure_hold
@pytest.mark.parametrize("path", list(PATHS))
async def test_a_tombstone_an_erasure_recorded_since_holds_back_leaves_no_record(
    log: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the document store writes a removal's record before its read of the
    erasure ledger: an erasure recorded after the caller's read refuses the tombstone, the
    document stays for the erasure to take, and the record would list a removal the call
    did not make. Fails too when a path reads the ledger other than `LEDGER_READS` times."""
    ledger = _ErasureSince()
    refuse_held = documents._refuse_held

    async def checks(rows: Any) -> None:
        ledger.open = True
        await refuse_held(rows)

    monkeypatch.setattr(erasure_hold, "_default_client", lambda: ledger)
    monkeypatch.setattr(documents, "_refuse_held", checks)
    _holds(monkeypatch, "")
    with pytest.raises(ErasureUnfinished):
        await PATHS[path](monkeypatch)
    assert log == [] and ledger.reads == LEDGER_READS[path]


@pytest.mark.parametrize("path", list(PATHS))
async def test_the_record_lands_right_before_the_first_write(
    log: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when an allowed document removal writes its tombstone before its record, or
    writes the record twice: a restore to a point after the record takes the document out
    again only when the record is in first."""
    _holds(monkeypatch, "")
    with pytest.raises(_Wrote):
        await PATHS[path](monkeypatch)
    assert [kind for kind, _ in log] == ["record", "write"]
    (record,) = log[0][1]
    assert record["kind"] == path and record["namespace"] == NS
    assert json.loads(record["body"])["addresses"] == [address_sha256(URI)]
    assert log[1][1] == [URI]


async def test_a_record_written_before_a_refused_tombstone_stays(
    log: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `knowledge.bulk_delete` that retired an orphaned source's chunks before
    its tombstones loses its record once the store refuses the tombstones: the chunks are
    gone, and only the record lets a restore take them out again."""
    _holds(monkeypatch, "held since")
    orphan = "doc://orphan.md"

    async def counts(*a: Any, **kw: Any) -> dict[str, int]:
        return {URI: 1, orphan: 1}

    async def retire_orphans(org: str, namespace: str, uris: list[str], now: Any) -> Any:
        log.append(("retire", list(uris)))
        return {u: 1 for u in uris}

    monkeypatch.setattr(chunks, "count_active_by_uri", counts)
    monkeypatch.setattr(writes, "_retire_orphans", retire_orphans)
    doc = _doc()
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[URI, orphan])
    with pytest.raises(LegalHoldError):
        async with writes._removal("knowledge.bulk_delete", ORG, NS, [URI, orphan]):
            await writes._bulk_delete_judged(body, [URI, orphan], [doc], [doc])
    assert [kind for kind, _ in log] == ["record", "retire"]
    assert log[1][1] == [orphan]

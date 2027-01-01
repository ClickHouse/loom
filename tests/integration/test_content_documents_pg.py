"""Knowledge writes as batches of their namespace's content writers (`content_documents`) on
a Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-writers.md#knowledge-writes): a write, a head change and a delete
each read back through the shard read and the content search, and a write over a head its
writer did not read sends nothing; a restore is found by both legs again, its term counts
equal to a recount; a move killed between its batches leaves two copies and its rerun one,
and one whose source was erased takes its copy back; an upload's original opens to bytes of
its SHA-256; a write's per-document rows and a carry's read back at their version, sealed
columns opened under its document key; a held tombstone and a dropped held source tag answer
423 and unreadable holds 503, each writing nothing; a shared copy's list reads back as its
main row stored it; and a turn's sync entries land with its batch, read through its head."""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, pg
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.pg_cursors import Row
from server.knowledge.app import (
    content_documents,
    content_erasure,
    content_recount,
    content_search,
    shard_reads,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app.content_documents import Text
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Embedded, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.legal_holds import Hold, Target
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import (
    pg_legal_holds,
    shard_heads,
    shard_sync,
    shard_writes,
    source_keys,
)
from server.knowledge.store.documents import build_document_row
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_search_pg import ZEBRA, _embeds
from tests.integration.test_vector_leg_pg import _values
from tests.unit.test_content_search import LEXICAL

pytestmark = pytest.mark.asyncio

URI = "doc://kb/plan"
TEXT = "the zebra crossing plan"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Batches sent at once, slices read whole, and a search budget no local statement
    reaches."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()


async def _namespace(shards: Shards, label: str) -> content_directory.Entry:
    return await directory_cases.place(unique_org(label), "docs", shards.pooled[0])


def _row(
    entry: content_directory.Entry, text: str, *, uri: str = URI, **fields: Any
) -> dict[str, Any]:
    """A loom.documents row of `entry`'s namespace, as the Postgres commit takes it."""
    return dict(
        build_document_row(
            prior=None,
            org=entry.org,
            namespace=entry.namespace,
            source_uri=uri,
            content=text,
            title=fields.pop("title", "plan"),
            revision=fields.pop("revision", 1),
            version=time.time_ns(),
            **fields,
        )
    )


def _tombstone(entry: content_directory.Entry, uri: str = URI) -> dict[str, Any]:
    return _row(entry, "", uri=uri, superseded_at=datetime.now(UTC).replace(tzinfo=None))


def _cut(text: str) -> Text:
    return Text([Chunk(idx=0, text=text, context=f"context of {text}")])


async def _write(
    entry: content_directory.Entry, text: str = TEXT, over: int = 0, **fields: Any
) -> int:
    """Write `text` at URI over version `over`; the version it wrote."""
    await content_documents.commit(
        [_row(entry, text, **fields)], over={URI: over}, texts={URI: _cut(text)}
    )
    head = await _head(entry)
    assert head is not None and head.state == "live"
    return head.content_version


async def _head(entry: content_directory.Entry, uri: str = URI) -> StoredHead | None:
    shard = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, [doc_address(uri)])
    return cb.current(found)


async def _read(
    entry: content_directory.Entry, uri: str = URI
) -> shard_reads.ContentDocument | None:
    return (await shard_reads.get(entry.org, entry.namespace, uri, principals())).document


async def _found(entry: content_directory.Entry) -> list[content_search.ContentHit]:
    answer = await content_search.search(
        entry.org,
        [entry.namespace],
        "zebra crossing",
        principals(),
        limit=5,
        lexical_weight=LEXICAL,
    )
    return list(answer.hits)


async def _shard_rows(
    entry: content_directory.Entry, sql: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    return await shard.query_all(
        sql, {"org_id": entry.org_id, "ns_id": entry.ns_id, **(params or {})}
    )


async def _document_key(
    entry: content_directory.Entry, head: StoredHead
) -> content_seal.DocumentKey:
    ref = (entry.namespace, head.row["source_id"], int(head.row["key_no"]))
    async with pg.connection() as conn:
        key = (await source_keys.read_keys(conn, entry.org, [ref]))[ref]
    wrap, _ = content_seal.subkeys(key)
    return content_seal.unwrap(wrap, bytes(head.row["wrapped_key"]))


async def test_a_write_a_head_change_and_a_delete_read_back_through_the_read_and_the_search(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-kinds")
    written = _row(entry, TEXT, agent="planner", user_id="ann", actor="user:ann")
    await content_documents.commit([written], over={URI: 0}, texts={URI: _cut(TEXT)})
    head = await _head(entry)
    assert head is not None and head.state == "live"
    version = head.content_version
    got = await _read(entry)
    assert got is not None
    assert (got.text, got.title, got.tags, got.revision) == (TEXT, "plan", (), 1)
    assert (got.agent, got.user_id, got.actor) == ("planner", "ann", "user:ann")
    assert (got.content_sha256, got.content_version) == (written["content_sha256"], version)
    assert [(h.source_uri, h.text) for h in await _found(entry)] == [(URI, TEXT)]

    # A write over no head, where one is, sends nothing.
    with pytest.raises(HeadMoved):
        await _write(entry, "a stale draft")
    assert await _head(entry) == head

    kept = _row(entry, TEXT, title="plan, renamed", tags=["kb"])
    await content_documents.commit([kept], over={URI: version})
    got = await _read(entry)
    assert got is not None and (got.title, got.tags, got.text) == ("plan, renamed", ("kb",), TEXT)
    assert got.content_version == version

    await content_documents.commit([_tombstone(entry)], over={URI: version})
    assert await _read(entry) is None
    assert await _found(entry) == []


async def test_a_restore_is_found_by_both_legs_with_the_term_counts_of_a_recount(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "kd-restore")
    version = await _write(entry)
    vector = Embedded(
        doc_key=doc_address(URI),
        content_version=version,
        chunk=0,
        model=entry.models[0],
        values=_values(entry, ZEBRA),
        scale=0.01,
        input_hmac=b"\x01" * 32,
        hidden=False,
        hidden_passage=0,
    )
    assert await cw.submit_vectors(entry, [vector]) == [True]
    await content_documents.commit([_tombstone(entry)], over={URI: version})
    _embeds(monkeypatch, entry)
    assert await _found(entry) == []

    await content_documents.restore(entry.org, entry.namespace, URI, version)
    [hit] = await _found(entry)
    assert (hit.source_uri, hit.text) == (URI, TEXT)
    assert hit.lexical_rank == 1 and hit.vector_rank == 1
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    assert await content_recount.recount_now(shard, entry.org_id, entry.ns_id, "it-restore") == 0
    # A second restore finds the head live, not the deleted version it restores.
    with pytest.raises(HeadMoved):
        await content_documents.restore(entry.org, entry.namespace, URI, version)


async def test_a_move_killed_between_its_batches_leaves_two_copies_and_its_rerun_one(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await _namespace(shards, "kd-move")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source)
    copy, tombstone = _row(target, TEXT), _tombstone(source)
    submit = content_documents._submit
    sent: list[int] = []

    async def killed(entry: content_directory.Entry, entries: Any) -> None:
        sent.append(len(entries))
        if len(sent) == 2:
            raise RuntimeError("killed between the batches")
        await submit(entry, entries)

    monkeypatch.setattr(content_documents, "_submit", killed)
    with pytest.raises(RuntimeError):
        await content_documents.move(
            copy, tombstone, copy_over=0, source_over=version, text=_cut(TEXT)
        )
    assert sent == [1, 1]
    assert (await _read(target)) is not None and (await _read(source)) is not None

    monkeypatch.setattr(content_documents, "_submit", submit)
    copied = await _head(target)
    assert copied is not None
    await content_documents.move(
        copy, tombstone, copy_over=copied.content_version, source_over=version, text=_cut(TEXT)
    )
    got = await _read(target)
    assert got is not None and got.text == TEXT
    assert await _read(source) is None


async def test_a_move_whose_source_was_erased_takes_its_copy_back(shards: Shards) -> None:
    source = await _namespace(shards, "kd-move-erased")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source, user_id="ann")
    assert await content_erasure.erase_user(source.org, "ann", ["ann"]) == 1
    with pytest.raises(DocumentErased):
        await content_documents.move(
            _row(target, TEXT, user_id="ann"),
            _tombstone(source),
            copy_over=0,
            source_over=version,
            text=_cut(TEXT),
        )
    assert await _head(target) is None
    assert await _read(target) is None


async def test_an_uploads_original_opens_to_bytes_of_its_sha256(shards: Shards) -> None:
    entry = await _namespace(shards, "kd-original")
    data = b"%PDF-1.7 the plan\n" * 100
    await content_documents.commit(
        [_row(entry, TEXT)], over={URI: 0}, texts={URI: _cut(TEXT)}, originals={URI: data}
    )
    [row] = await _shard_rows(
        entry,
        "SELECT toString(sha256) AS sha256, hold_no, part, hex(data) AS data, size "
        "FROM document_blobs "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert (row["hold_no"], row["part"], row["size"]) == (0, 0, len(data))
    address = (entry.namespace, DIRECT)
    async with pg.transaction() as conn:
        _, key = (await source_keys.writer_keys(conn, entry.org, [address]))[address]
    _, sealing = content_seal.subkeys(key)
    at = content_seal.original_place(entry.org_id, entry.ns_id, row["sha256"], 0, 0)
    opened = content_seal.open_original(bytes.fromhex(row["data"]), sealing, at)
    assert opened == data and hashlib.sha256(opened).hexdigest() == row["sha256"]


async def test_per_document_rows_read_back_at_their_version_opened_under_its_key(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-carried")
    parse = {"source_uri": URI, "doc_version": 1, "version": 1, "sections_enc": ["Intro"]}
    dataset = {
        "source_uri": URI,
        "dataset_id": "sales",
        "doc_version": 1,
        "snapshot_id": 1,
        "version": 1,
        "name": "quarterly sales",
    }
    await content_documents.commit(
        [_row(entry, TEXT)],
        over={URI: 0},
        texts={URI: _cut(TEXT)},
        carried={URI: {"document_parses": [parse], "datasets": [dataset]}},
    )
    head = await _head(entry)
    assert head is not None
    version = head.content_version
    parses = (
        "SELECT content_version, sections_enc FROM document_parses FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
    )
    [stored] = await _shard_rows(entry, parses)
    key = await _document_key(entry, head)
    at = content_seal.place(
        "document_parses", "sections_enc", entry.org_id, entry.ns_id, doc_address(URI), version
    )
    assert stored["content_version"] == version
    assert content_seal.unseal(stored["sections_enc"], key, at) == ["Intro"]
    [sales] = await _shard_rows(
        entry,
        "SELECT content_version, name FROM datasets "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    assert (sales["content_version"], sales["name"]) == (version, "quarterly sales")

    # A carry alone writes a later row of the same version.
    again = {**parse, "version": 2, "sections_enc": ["Intro", "Plan"]}
    await content_documents.carry(
        entry.org, entry.namespace, URI, version, {"document_parses": [again]}
    )
    [stored] = await _shard_rows(entry, parses)
    assert stored["content_version"] == version
    assert content_seal.unseal(stored["sections_enc"], key, at) == ["Intro", "Plan"]


async def _place_hold(org: str, hold_no: int, *targets: Target) -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    hold = Hold(
        org=org,
        namespace="docs",
        hold_no=hold_no,
        state="active",
        reason="matter",
        targets=targets,
        placed_by="human:ann",
        placed_at=now,
        updated_by="human:ann",
        updated_at=now,
        released_by="",
        released_at=None,
        erased_at=None,
        version=time.time_ns(),
    )
    await pg_legal_holds.record([hold_row(hold)])


async def test_a_held_delete_and_a_dropped_held_tag_answer_423_and_unread_holds_503(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-held")
    version = await _write(entry, tags=[source_tag("drive")])
    await _place_hold(entry.org, 1, Target("source", "drive"))
    before = await _head(entry)

    with pytest.raises(LegalHoldError) as held:
        await content_documents.commit([_tombstone(entry)], over={URI: version})
    assert held.value.status_code == 423
    untagged = _row(entry, TEXT, tags=[])
    with pytest.raises(LegalHoldError):
        await content_documents.commit([untagged], over={URI: version})
    assert await _head(entry) == before

    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, targets, placed_at, "
        "updated_at, version) VALUES ($1, 'docs', 2, 'active', $2, now(), now(), 1)",
        entry.org,
        '[["namespace", "docs", ""]]',
    )
    with pytest.raises(HoldsUnreadableError) as unread:
        await content_documents.commit([_tombstone(entry)], over={URI: version})
    assert unread.value.status_code == 503
    assert await _head(entry) == before


async def test_a_shared_copys_list_reads_back_as_its_row_stored_it(shards: Shards) -> None:
    entry = await _namespace(shards, "kd-lists")
    access = to_json(
        AccessList(emails=("ann@example.com",), checked_at="2026-01-02T03:04:05+00:00")
    )
    row = {**_row(entry, TEXT), "access_json": access}
    await content_documents.commit([row], over={URI: 0}, texts={URI: _cut(TEXT)})
    assert await shard_heads.head_lists(entry.org, entry.namespace, [URI]) == {URI: access}


async def test_a_turns_sync_entries_land_with_its_batch_and_read_through_its_head(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-sync")
    source = uuid.uuid4()
    turn = shard_sync.entry_rows(source, "it-sync", "drive", {"files": {"file-1": URI}})
    await content_documents.commit(
        [_row(entry, TEXT)], over={URI: 0}, texts={URI: _cut(TEXT)}, sync=turn
    )
    await shard_sync.put(entry.org, "it-sync", entry.namespace, "drive", Row(str(source), "p2"))
    assert await shard_sync.members("it-sync", entry.org, entry.namespace, "drive") == [
        ("files", URI)
    ]

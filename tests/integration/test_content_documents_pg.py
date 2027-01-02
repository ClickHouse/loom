"""Knowledge writes as batches of their namespace's content writers (`content_documents`) on
a Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-writers.md#knowledge-writes).

A write reads back every field of its document, sealed ones opened under its key, and its
hidden passages as a read serves them. A head change and a delete read back through the
shard read and the content search, and a write over a head its writer did not read sends
nothing. A restore is found by both legs again, with term counts equal to a recount, and
one undone under an erasure is erased.

A move's copy lands before its source's tombstone, so a move cut off between them leaves
two copies and its rerun one. A copy of an erased source writes nothing. A copy whose
tombstone is refused is taken back; when its source's namespace is being erased, it is
erased instead, so the masking pass deletes its rows.

An upload's original opens to bytes of its SHA-256. A write's per-document rows and a
carry's read back at their version, sealed columns opened under its document key, and a
carry onto an erased version is refused. A held tombstone and a dropped held source tag
answer 423 by row beside the rows written, and unreadable holds 503. A shared copy's list
and parts metadata read back as its row stored them. A turn's sync entries land with its
batch, a refused row's too, or alone, read through its head.

The masking pass deletes an original no live version names once main's sweep's grace passed,
and a copy of a hold no longer active, while one another live document names, one an
unexpired upload holds and a held namespace's uploads stay. A user erasure deletes the
user's originals before it answers, and an erased copy's take-back the originals it stored,
but one a held document names."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, pg
from server.core.errors import ErasureRunningError, HoldsUnreadableError, LegalHoldError
from server.core.pg_cursors import Row
from server.erasure.app import content_masking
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
from server.knowledge.app.shard_reads import ContentDocument
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import principals
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Embedded, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.hidden_text import (
    HiddenSpan,
    ServedPassage,
    label,
    passage_sha256,
    spans_json,
)
from server.knowledge.domain.legal_holds import PRESERVED, Hold, Target
from server.knowledge.domain.source_fields import PARTS_INLINE_KEY
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import (
    pg_legal_holds,
    shard_heads,
    shard_segments,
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
    refused = await content_documents.commit(
        [_row(entry, text, **fields)], over={URI: over}, texts={URI: _cut(text)}
    )
    assert refused == {}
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


async def _place_hold(org: str, hold_no: int, *targets: Target, namespace: str = "docs") -> None:
    now = datetime.now(UTC).replace(tzinfo=None)
    hold = Hold(
        org=org,
        namespace=namespace,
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


async def _segment_count(entry: content_directory.Entry, version: int) -> int:
    [row] = await _shard_rows(
        entry,
        "SELECT count() AS n FROM segments WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND doc_key = {k:FixedString(16)} "
        "AND content_version = {v:UInt64}",
        {"k": doc_address(URI), "v": version},
    )
    return int(row["n"])


async def test_a_write_reads_back_every_field_of_its_document_sealed_ones_opened(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-fields")
    metadata = json.dumps({"team": "planning", PARTS_INLINE_KEY: "appendix"})
    written = _row(
        entry,
        TEXT,
        tags=["kb"],
        agent="planner",
        user_id="ann",
        actor="user:ann",
        session_id="s-1",
        source_class="imported",
        author_kind="agent",
        description="the plan for the crossing",
        change_note="first draft",
        metadata=metadata,
        format="markdown",
    )
    before = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5)
    assert await content_documents.commit([written], over={URI: 0}, texts={URI: _cut(TEXT)}) == {}
    head = await _head(entry)
    assert head is not None and head.state == "live"
    got = await _read(entry)
    assert got is not None
    assert before <= got.ins_time.replace(tzinfo=None) <= before + timedelta(minutes=10)
    assert got == ContentDocument(
        namespace=entry.namespace,
        source_uri=URI,
        title="plan",
        tags=("kb",),
        revision=1,
        content_version=head.content_version,
        content_sha256=written["content_sha256"],
        state="live",
        # A column main materializes from the metadata, which its rows never hold.
        source_link="",
        source_class="imported",
        author_kind="agent",
        actor="user:ann",
        user_id="ann",
        agent="planner",
        session_id="s-1",
        ins_time=got.ins_time,
        text=TEXT,
        passages=(),
        omitted=0,
    )
    # What no plain column holds is sealed into the head, opened under its document key.
    at = {URI: (head.content_version, False)}
    [version] = (
        await shard_segments.versions_at(entry.org, entry.namespace, at, sealed=True)
    ).values()
    # Each time to the second, as main's head keeps it.
    assert version.sealed == cc.sealed_fields(content_documents._as_stored(written))
    assert (version.sealed["description"], version.sealed["change_note"]) == (
        "the plan for the crossing",
        "first draft",
    )
    assert (version.sealed["metadata"], version.sealed["format"]) == (metadata, "markdown")
    assert version.sealed["doc_id"] == written["doc_id"]
    assert [s.text for s in version.segments] == [TEXT]
    # A list refresh reads the parts the metadata names beside the list.
    assert await shard_heads.head_lists_with_metadata(entry.org, entry.namespace, [URI]) == {
        URI: ("", metadata)
    }


async def test_a_writes_hidden_passages_read_back_as_a_read_serves_them(shards: Shards) -> None:
    entry = await _namespace(shards, "kd-hidden")
    secret, slide = "the secret route", "the slide notes"
    text = f"{TEXT}\n\n{secret}\n\n{slide}"
    spans = [
        HiddenSpan(passage_sha256(p), reason, "", text.index(p), text.index(p) + len(p))
        for p, reason in ((secret, "vanish"), (slide, "hidden_slide"))
    ]
    row = _row(entry, text, hidden_json=spans_json(spans, checked=True), hidden_checked=1)
    assert await content_documents.commit([row], over={URI: 0}, texts={URI: _cut(text)}) == {}
    head = await _head(entry)
    assert head is not None
    got = await _read(entry)
    # The hidden passage left out with its separator; the hidden slide kept and listed.
    served = f"{TEXT}\n\n{slide}"
    assert got is not None and (got.text, got.omitted) == (served, 1)
    start = served.index(slide)
    passage = ServedPassage(
        passage_sha256(slide),
        "hidden_slide",
        label("hidden_slide"),
        "",
        start,
        start + len(slide),
        False,
    )
    assert got.passages == (passage,)
    at = {URI: (head.content_version, False)}
    [version] = (await shard_segments.versions_at(entry.org, entry.namespace, at)).values()
    assert version.hidden_checked
    assert [h for s in version.segments for h in s.spans] == spans


async def test_a_head_change_and_a_delete_read_back_through_the_read_and_the_search(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-kinds")
    version = await _write(entry, agent="planner")
    assert [(h.source_uri, h.text) for h in await _found(entry)] == [(URI, TEXT)]
    head = await _head(entry)

    # A write over no head, where one is, sends nothing.
    with pytest.raises(HeadMoved):
        await _write(entry, "a stale draft")
    assert await _head(entry) == head

    kept = _row(entry, TEXT, title="plan, renamed", tags=["kb"], agent="planner")
    assert await content_documents.commit([kept], over={URI: version}) == {}
    got = await _read(entry)
    assert got is not None
    assert (got.title, got.tags, got.text, got.agent) == ("plan, renamed", ("kb",), TEXT, "planner")
    assert got.content_version == version

    assert await content_documents.commit([_tombstone(entry)], over={URI: version}) == {}
    assert await _read(entry) is None
    assert await _found(entry) == []


def _admitted(row: dict[str, Any]) -> DocumentAdmission:
    """The suites' admission of `row`'s text, as a write reads it before its commit."""
    pairs = frozenset({(str(row["source_uri"]), str(row["content_sha256"]))})
    return DocumentAdmission(str(row["org"]), str(row["namespace"]), pairs)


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
    assert await content_documents.commit([_tombstone(entry)], over={URI: version}) == {}
    _embeds(monkeypatch, entry)
    assert await _found(entry) == []

    back = _row(entry, TEXT)
    await content_documents.restore(back, admission=_admitted(back), over=version)
    [hit] = await _found(entry)
    assert (hit.source_uri, hit.text) == (URI, TEXT)
    assert hit.lexical_rank == 1 and hit.vector_rank == 1
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    assert await content_recount.recount_now(shard, entry.org_id, entry.ns_id, "it-restore") == 0
    # A second restore finds the head live, not the deleted version it restores.
    with pytest.raises(HeadMoved):
        await content_documents.restore(back, admission=_admitted(back), over=version)


async def _copy(
    source: content_directory.Entry, target: content_directory.Entry, version: int, over: int = 0
) -> dict[str, Any]:
    """A move's copy of URI, version `version` in `source`, into `target` over `over`; the
    copy's row."""
    row = _row(target, TEXT)
    await content_documents.copy(
        row,
        admission=_admitted(row),
        over=over,
        source=source.namespace,
        source_over=version,
    )
    return row


async def test_a_moves_copy_lands_before_its_tombstone_so_a_crash_between_leaves_two_copies(
    shards: Shards,
) -> None:
    source = await _namespace(shards, "kd-move")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source)
    await _copy(source, target, version)
    # A move cut off here leaves both copies; its rerun finds the copy and copies over it.
    assert (await _read(target)) is not None and (await _read(source)) is not None
    copied = await _head(target)
    assert copied is not None
    await _copy(source, target, version, over=copied.content_version)
    await content_documents.insert_one(_tombstone(source), admission=NO_NEW_TEXT, over=version)
    got = await _read(target)
    assert got is not None and got.text == TEXT
    assert await _read(source) is None


async def test_a_copy_of_an_erased_source_is_refused_with_nothing_written(
    shards: Shards,
) -> None:
    source = await _namespace(shards, "kd-move-erased")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source, user_id="ann")
    assert await content_erasure.erase_user(source.org, "ann", ["ann"]) == 1
    with pytest.raises(DocumentErased):
        await _copy(source, target, version)
    assert await _head(target) is None


async def _delete_source(
    source: content_directory.Entry, copy: dict[str, Any], version: int, uri: str = URI
) -> None:
    """A move's tombstone of `uri` in `source` as its call site sends it once switched
    (`move._delete_and_record`): a refusal takes the copy back, erasing it on an erasure's,
    and is raised."""
    try:
        tombstone = _tombstone(source, uri)
        await content_documents.insert_one(tombstone, admission=NO_NEW_TEXT, over=version)
    except content_documents.MOVE_REFUSALS as e:
        erased = isinstance(e, content_documents.MOVE_ERASED)
        await content_documents.take_back(copy, 0, erased=erased)
        raise


async def test_a_copy_whose_sources_namespace_is_being_erased_is_erased_on_its_take_back(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure drops the source's namespace once the copy landed: the tombstone is
    refused with ERASURE_RUNNING, and the copy, which holds that namespace's text, is erased
    as an erased source's is, not taken back."""
    source = await _namespace(shards, "kd-move-dropping")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source)
    copy = await _copy(source, target, version)
    async with content_directory.writing() as w:
        await content_directory.set_state(w, source.org, source.namespace, "dropping")
    content_directory.forget(source.org)  # as the state's notice makes a process do
    with pytest.raises(ErasureRunningError):
        await _delete_source(source, copy, version)
    await _erased_then_masked(target, monkeypatch)


async def test_a_restore_undone_under_an_erasure_is_erased_and_served_nowhere(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure may reach a document its restore wrote back (`restore._drop_restored`):
    the version made live again is erased at once, whatever the erasure passed."""
    entry = await _namespace(shards, "kd-restore-undo")
    version = await _write(entry)
    assert await content_documents.commit([_tombstone(entry)], over={URI: version}) == {}
    back = _row(entry, TEXT)
    await content_documents.restore(back, admission=_admitted(back), over=version)
    assert await _read(entry) is not None
    await content_documents.drop_restored(entry.org, entry.namespace, URI, version)
    await _erased_then_masked(entry, monkeypatch)


async def _erased_then_masked(
    target: content_directory.Entry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """URI's version in `target` is erased, served nowhere, and its rows, which hold the
    erased text, go at the next masking pass."""
    assert await _head(target) is None
    assert await _read(target) is None
    shard_id = target.shard_of(doc_address(URI))
    shard = await content_directory.writer_client(shard_id)
    [copy] = await shard_writes.heads_of(shard, target.org_id, target.ns_id, [doc_address(URI)])
    assert copy.state == "erased"
    assert await _segment_count(target, copy.content_version) == 1
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    await content_masking.mask_shard(shard_id, content_masking.Result())
    assert await _segment_count(target, copy.content_version) == 0


async def test_a_copy_whose_sources_tombstone_a_hold_refuses_is_taken_back(
    shards: Shards,
) -> None:
    source = await _namespace(shards, "kd-move-held")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    version = await _write(source, tags=[source_tag("drive")])
    copy = await _copy(source, target, version)
    await _place_hold(source.org, 1, Target("source", "drive"))
    with pytest.raises(LegalHoldError) as held:
        await _delete_source(source, copy, version)
    assert str(held.value) == PRESERVED["delete"]
    assert await _head(target) is None
    assert await _read(target) is None
    got = await _read(source)
    assert got is not None and got.content_version == version


async def test_an_uploads_original_opens_to_bytes_of_its_sha256(shards: Shards) -> None:
    entry = await _namespace(shards, "kd-original")
    data = b"%PDF-1.7 the plan\n" * 100
    refused = await content_documents.commit(
        [_row(entry, TEXT)], over={URI: 0}, texts={URI: _cut(TEXT)}, originals={URI: [data]}
    )
    assert refused == {}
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


# -- originals no live version needs (docs/architecture/content-shards.md#originals) -------

PLAN, NOTES = b"%PDF-1.7 the plan\n" * 10, b"%PDF-1.7 the notes\n" * 10


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _upload(
    entry: content_directory.Entry, data: bytes, *, uri: str = URI, **fields: Any
) -> int:
    """Write an upload at `uri` whose original is `data`, which its head names: the version
    it wrote."""
    row = _row(entry, TEXT, uri=uri, blob_path=_sha(data), **fields)
    refused = await content_documents.commit(
        [row], over={uri: 0}, texts={uri: _cut(TEXT)}, originals={uri: [data]}
    )
    assert refused == {}
    head = await _head(entry, uri)
    assert head is not None and head.row["originals"] == [_sha(data)]
    return head.content_version


async def _delete(entry: content_directory.Entry, version: int, uri: str = URI) -> None:
    refused = await content_documents.commit([_tombstone(entry, uri)], over={uri: version})
    assert refused == {}


async def _pending_upload(entry: content_directory.Entry, data: bytes, user_id: str) -> None:
    """An unexpired upload of `data` in `entry`'s namespace, not ingested yet."""
    await pg.execute(
        "INSERT INTO loom.knowledge_uploads (org, namespace, upload_id, sha256, size, user_id, "
        "expires_at) VALUES ($1, $2, $3, $4, $5, $6, now() + interval '1 hour')",
        entry.org,
        entry.namespace,
        uuid.uuid4(),
        _sha(data),
        len(data),
        user_id,
    )


async def _originals(entry: content_directory.Entry) -> set[tuple[str, int]]:
    """(sha256, hold_no) of each original of `entry`'s namespace on its shard."""
    rows = await _shard_rows(
        entry,
        "SELECT DISTINCT toString(sha256) AS sha, hold_no FROM document_blobs "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}",
    )
    return {(str(r["sha"]), int(r["hold_no"])) for r in rows}


async def _mask(
    entry: content_directory.Entry, monkeypatch: pytest.MonkeyPatch, *, grace_s: int
) -> content_masking.Result:
    """One masking run of `entry`'s shard, with main's sweep's grace `grace_s`."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    monkeypatch.setattr(settings, "document_blob_min_age_seconds", grace_s)
    result = content_masking.Result()
    await content_masking.mask_shard(entry.shard_of(doc_address(URI)), result)
    return result


async def test_a_deleted_documents_original_leaves_its_shard_once_the_grace_passed(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The masking pass deletes an original no live version names once nothing wrote it for
    main's sweep's grace, and keeps it before; a live document's stays, and so does one an
    unexpired upload holds."""
    entry = await _namespace(shards, "kd-orig-deleted")
    version = await _upload(entry, PLAN)
    await _upload(entry, NOTES, uri="doc://kb/notes")
    uploaded = b"%PDF-1.7 uploaded again\n" * 10
    again = await _upload(entry, uploaded, uri="doc://kb/again")
    await _delete(entry, version)
    await _delete(entry, again, "doc://kb/again")
    await _pending_upload(entry, uploaded, "bob")
    assert (await _mask(entry, monkeypatch, grace_s=3600)).originals == 0
    everything = {(_sha(PLAN), 0), (_sha(NOTES), 0), (_sha(uploaded), 0)}
    assert await _originals(entry) == everything
    assert (await _mask(entry, monkeypatch, grace_s=0)).originals == 1
    assert await _originals(entry) == {(_sha(NOTES), 0), (_sha(uploaded), 0)}


async def test_an_original_another_live_document_names_stays_until_it_ends_too(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "kd-orig-shared")
    first = await _upload(entry, PLAN)
    second = await _upload(entry, PLAN, uri="doc://kb/copy")
    await _delete(entry, first)
    await _mask(entry, monkeypatch, grace_s=0)
    assert await _originals(entry) == {(_sha(PLAN), 0)}
    await _delete(entry, second, "doc://kb/copy")
    await _mask(entry, monkeypatch, grace_s=0)
    assert await _originals(entry) == set()


async def test_a_held_namespaces_originals_stay_until_the_hold_is_released_then_go(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a hold of the namespace is active its uploads' originals stay, as main's sweep
    skips a held namespace, and so does the copy the hold keeps under its own key; once it
    is released, both go. A released hold's copy goes while another hold is active."""
    entry = await _namespace(shards, "kd-orig-held")
    version = await _upload(entry, PLAN)
    await _place_hold(entry.org, 1, Target("source", "crm"))
    await _delete(entry, version)
    shard = await content_directory.writer_client(entry.shard_of(doc_address(URI)))
    names = {"org": entry.org, "namespace": entry.namespace, "part": 0, "data": "x", "size": 1}
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id}
    copies = [{**ids, **names, "sha256": _sha(NOTES), "hold_no": n} for n in (1, 2)]
    await shard.insert("document_blobs", copies)
    # A copy of hold 2, which is not active, goes; hold 1's stays.
    await _mask(entry, monkeypatch, grace_s=0)
    assert await _originals(entry) == {(_sha(PLAN), 0), (_sha(NOTES), 1)}
    await pg.execute(
        "UPDATE loom.legal_holds SET state = 'released' WHERE org = $1 AND hold_no = 1",
        entry.org,
    )
    await _mask(entry, monkeypatch, grace_s=0)
    assert await _originals(entry) == set()


async def test_a_user_erasure_deletes_the_users_originals_before_it_answers(
    shards: Shards,
) -> None:
    """Once the user step returns, the originals of the user's uploads are gone from the
    shard, with no masking pass, but one another user's live document names and one
    another user's unexpired upload holds; another user's stay."""
    entry = await _namespace(shards, "kd-orig-user")
    await _upload(entry, PLAN, user_id="ann")
    shared = b"%PDF-1.7 shared\n" * 10
    await _upload(entry, shared, uri="doc://kb/ann-shared", user_id="ann")
    await _upload(entry, shared, uri="doc://kb/bob-shared", user_id="bob")
    await _upload(entry, NOTES, uri="doc://kb/bob", user_id="bob")
    pending = b"%PDF-1.7 pending\n" * 10
    await _upload(entry, pending, uri="doc://kb/ann-pending", user_id="ann")
    await _pending_upload(entry, pending, "bob")
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 3
    assert await _originals(entry) == {(_sha(shared), 0), (_sha(NOTES), 0), (_sha(pending), 0)}
    rows = await _shard_rows(
        entry,
        "SELECT count() AS n FROM document_blobs WHERE org_id = {org_id:UInt64} "
        "AND ns_id = {ns_id:UInt64} AND user_id = 'ann' AND sha256 NOT IN {kept:Array(String)}",
        {"kept": [_sha(shared), _sha(pending)]},
    )
    assert rows == [{"n": 0}]


async def test_an_erased_copys_take_back_deletes_the_originals_it_stored(
    shards: Shards,
) -> None:
    """An erasure reaches the source between a move's copy and its tombstone: the take-back
    erases the copy's versions and deletes the originals the copy stored in the target,
    while one another live document of the target names stays, and so does one that a
    deleted document an active hold names names, though the copy's erased versions name it
    too."""
    source = await _namespace(shards, "kd-orig-move")
    target = await directory_cases.place(source.org, "archive", shards.pooled[0])
    await _upload(target, NOTES, uri="doc://kb/kept")
    held, held_uri = b"%PDF-1.7 held\n" * 10, "doc://kb/held"
    await _delete(target, await _upload(target, held, uri=held_uri), held_uri)
    await _place_hold(target.org, 1, Target("document", held_uri), namespace=target.namespace)
    moved = {f"doc://kb/moved-{n}": data for n, data in enumerate((PLAN, NOTES, held))}
    copies: dict[str, tuple[dict[str, Any], int]] = {}
    for uri, data in moved.items():
        version = await _upload(source, data, uri=uri)
        row = _row(target, TEXT, uri=uri, blob_path=_sha(data))
        await content_documents.copy(
            row,
            admission=_admitted(row),
            over=0,
            source=source.namespace,
            source_over=version,
            originals=[data],
        )
        copies[uri] = (row, version)
    async with content_directory.writing() as w:
        await content_directory.set_state(w, source.org, source.namespace, "dropping")
    content_directory.forget(source.org)  # as the state's notice makes a process do
    for uri, (row, version) in copies.items():
        with pytest.raises(ErasureRunningError):
            await _delete_source(source, row, version, uri)
        assert await _head(target, uri) is None
    assert await _originals(target) == {(_sha(NOTES), 0), (_sha(held), 0)}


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
    refused = await content_documents.commit(
        [_row(entry, TEXT)],
        over={URI: 0},
        texts={URI: _cut(TEXT)},
        carried={URI: {"document_parses": [parse], "datasets": [dataset]}},
    )
    assert refused == {}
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


async def test_a_carry_onto_an_erased_version_is_refused_and_writes_nothing(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-carry-erased")
    version = await _write(entry, user_id="ann")
    assert await content_erasure.erase_user(entry.org, "ann", ["ann"]) == 1
    # A row with no sealed column, which would still name the erased user's document.
    dataset = {
        "source_uri": URI,
        "dataset_id": "sales",
        "doc_version": 1,
        "snapshot_id": 1,
        "version": 1,
        "name": "ann's sales",
    }
    with pytest.raises(DocumentErased):
        await content_documents.carry(
            entry.org, entry.namespace, URI, version, {"datasets": [dataset]}
        )
    datasets = "SELECT count() AS n FROM datasets WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64}"
    assert await _shard_rows(entry, datasets) == [{"n": 0}]


FREE = "doc://kb/free"


async def test_a_held_delete_and_a_dropped_held_tag_answer_423_by_row_and_unread_holds_503(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-held")
    version = await _write(entry, tags=[source_tag("drive")])
    free = _row(entry, "free notes", uri=FREE)
    assert (
        await content_documents.commit([free], over={FREE: 0}, texts={FREE: _cut("free notes")})
        == {}
    )
    freed = await _head(entry, FREE)
    assert freed is not None
    await _place_hold(entry.org, 1, Target("source", "drive"))
    before = await _head(entry)

    # The held row is refused, the other row of the call written.
    tombstones = [_tombstone(entry), _tombstone(entry, FREE)]
    refused = await content_documents.commit(
        tombstones, over={URI: version, FREE: freed.content_version}
    )
    assert list(refused) == [URI]
    held = refused[URI]
    assert isinstance(held, LegalHoldError) and held.status_code == 423
    assert (str(held), held.extra["source_uri"]) == (PRESERVED["delete"], URI)
    assert await _head(entry) == before
    assert await _read(entry, FREE) is None

    # A dropped source tag is refused with the retag wording; the turn's sync entries land.
    source = uuid.uuid4()
    turn = shard_sync.entry_rows(source, "it-held", "drive", {"files": {"file-1": URI}})
    untagged = _row(entry, TEXT, tags=[])
    refused = await content_documents.commit([untagged], over={URI: version}, sync=turn)
    assert list(refused) == [URI] and str(refused[URI]) == PRESERVED["retag"]
    assert await _head(entry) == before
    await shard_sync.put(entry.org, "it-held", entry.namespace, "drive", Row(str(source), "p2"))
    assert await shard_sync.members("it-held", entry.org, entry.namespace, "drive") == [
        ("files", URI)
    ]

    await pg.execute(
        "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, targets, placed_at, "
        "updated_at, version) VALUES ($1, 'docs', 2, 'active', $2, now(), now(), 1)",
        entry.org,
        '[["namespace", "docs", ""]]',
    )
    refused = await content_documents.commit([_tombstone(entry)], over={URI: version})
    unread = refused[URI]
    assert isinstance(unread, HoldsUnreadableError) and unread.status_code == 503
    assert await _head(entry) == before


async def test_a_shared_copys_list_and_parts_read_back_as_its_row_stored_them(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-lists")
    access = to_json(
        AccessList(emails=("ann@example.com",), checked_at="2026-01-02T03:04:05+00:00")
    )
    row = {**_row(entry, TEXT), "access_json": access}
    plain = {**_row(entry, TEXT, uri=FREE, metadata=json.dumps({"team": "planning"}))}
    texts = {URI: _cut(TEXT), FREE: _cut(TEXT)}
    assert await content_documents.commit([row, plain], over={}, texts=texts) == {}
    assert await shard_heads.head_lists(entry.org, entry.namespace, [URI, FREE]) == {
        URI: access,
        FREE: "",
    }
    # Metadata that names no embedded parts is left out, as the Postgres twin leaves it.
    assert await shard_heads.head_lists_with_metadata(entry.org, entry.namespace, [URI, FREE]) == {
        URI: (access, ""),
        FREE: ("", ""),
    }


async def test_a_turns_sync_entries_land_with_its_batch_or_alone_and_read_through_its_head(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "kd-sync")
    source = uuid.uuid4()
    turn = shard_sync.entry_rows(source, "it-sync", "drive", {"files": {"file-1": URI}})
    refused = await content_documents.commit(
        [_row(entry, TEXT)], over={URI: 0}, texts={URI: _cut(TEXT)}, sync=turn
    )
    assert refused == {}
    await shard_sync.put(entry.org, "it-sync", entry.namespace, "drive", Row(str(source), "p2"))
    assert await shard_sync.members("it-sync", entry.org, entry.namespace, "drive") == [
        ("files", URI)
    ]

    # A turn that changed only its maps sends its entries alone.
    maps = {"files": {"file-2": FREE}}
    moved = shard_sync.entry_rows(source, "it-sync", "drive", maps, gone={"files": ["file-1"]})
    await content_documents.sync_turn(entry.org, entry.namespace, moved)
    await shard_sync.put(entry.org, "it-sync", entry.namespace, "drive", Row(str(source), "p3"))
    assert await shard_sync.members("it-sync", entry.org, entry.namespace, "drive") == [
        ("files", FREE)
    ]

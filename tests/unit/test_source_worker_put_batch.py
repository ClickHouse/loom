"""knowledge.source.worker.put_batch: up to 500 documents of a claimed turn in one call,
each answered as its put would be and written whole or not at all, the call stopped at
the first entry that fails. What one batch writes and reads, which entry ends it, what a
document type's bytes cost, and the bounds of a call. The registry, the lease table and
the documents are in memory."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from typing import Any

import pydantic
import pytest

from server.core.errors import LoomServerError, ModelCallRefused, ProviderUnavailableError
from server.embedding import EmbedderInputTooLarge
from server.erasure.app import speaker_entries
from server.knowledge.api.models_source_worker import (
    BATCH_ENTRIES_MAX,
    KnowledgeSourceWorkerPutBatchInput,
)
from server.knowledge.app import extractors, ingest_lane, screening, source_push_turns
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.extract.artifact import Artifact, Block, Coverage
from server.knowledge.domain.source_controls import Controls
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as source_store
from tests.unit import test_keep_out_content as kept
from tests.unit import test_source_worker_ops as ops
from tests.unit.principals import acting_as
from tests.unit.test_bulk_screening import CLOUD
from tests.unit.test_bulk_screening import reads as reads  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

PUT_BATCH = "knowledge.source.worker.put_batch"
PDF = "application/pdf"
PDF_BYTES = b"%PDF-1.7 tide tables for the north quay"


def _entry(document_id: str, text: str | None = None, **fields: Any) -> dict[str, Any]:
    return ops._upload(
        document_id, text or f"# {document_id}\n\nThe text of {document_id}.", **fields
    )


def _document(document_id: str, data: bytes = PDF_BYTES, **fields: Any) -> dict[str, Any]:
    """An entry of a document type: base64 of its bytes and their hash."""
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(data).hexdigest(),
        "title": "Tide tables",
        "mime_type": PDF,
        "payload": base64.b64encode(data).decode(),
        "payload_encoding": "base64",
        **fields,
    }


def _body(claim: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": ops.ORG,
        "namespace": ops.HOME,
        "name": "notes",
        "claim": claim,
        "entries": list(entries),
    }


def _batch(claim: str, *entries: dict[str, Any], auth: Any = None) -> Any:
    async def call() -> Any:
        with acting_as(ops._worker() if auth is None else auth):
            return await ingest_lane.handle_knowledge_source_worker_put_batch(
                KnowledgeSourceWorkerPutBatchInput(**_body(claim, *entries))
            )

    return asyncio.run(call())


def _statuses(answer: Any) -> list[str]:
    return [r.status for r in answer.results]


class _Extractor:
    """The deployment's extractor: each call it takes, and what it answers."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: BaseException | None = None

    async def extract(self, data: bytes, **kw: Any) -> Artifact:
        self.calls.append({"data": data, **kw})
        if self.error is not None:
            raise self.error
        return Artifact(
            format=kw["declared_format"],
            parser="test",
            parser_version="1",
            blocks=(
                Block(id="b0", type="heading", text="Tide tables", depth=1),
                Block(id="b1", type="paragraph", text="High water is two hours after transit."),
            ),
            coverage=Coverage(unit="pages", total=1, extracted=1),
        )


@pytest.fixture
def lane(world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> ops._Library:
    """The library, with the one read of the copies at a batch's addresses
    (`documents_at`) answered from it, as the statement reads the live rows."""

    async def documents_at(
        org: str, namespace: str, uris: Any, **_: Any
    ) -> dict[str, dict[str, Any]]:
        library.stored_at_reads.append(("batch", sorted(uris)))
        out: dict[str, dict[str, Any]] = {}
        for uri in uris:
            row = library.docs.get(uri)
            if row is None or row.get("superseded_at") is not None:
                continue
            metadata = json.loads(row["metadata"] or "{}")
            shown = library._shown(uri)
            out[uri] = {
                "actor": row["actor"],
                "title": row["title"],
                "source_revision": metadata.get("source_revision", ""),
                "bytes_sha256": metadata.get("source_bytes_sha256", ""),
                "content_sha256": shown["content_sha256"],
                "searchable": shown["searchable"],
                "access": shown["access"],
            }
        return out

    world.documents_at = documents_at  # type: ignore[attr-defined]
    monkeypatch.setattr(ingest_lane, "store", world)
    return library


@pytest.fixture
def extractor(monkeypatch: pytest.MonkeyPatch) -> _Extractor:
    fake = _Extractor()
    monkeypatch.setattr(extractors, "extract", fake.extract)
    return fake


def test_a_batch_stores_each_entry_as_its_put_would_in_one_write(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch's entries are not stored as the source's imported copies with a
    put's tags and metadata, or take more than one embedding call, one chunks insert, one
    documents commit and one audit row."""
    src = world.assign()
    claim = ops._claim().claim
    commits: list[int] = []

    async def insert_many(batch: Any, **kw: Any) -> int:
        commits.append(len(batch))
        return await lane.insert_many(batch, **kw)

    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    uris = [assigned_uri(src.source_id, f"page-{n}") for n in (1, 2, 3)]
    assert [(r.status, r.source_uri) for r in answer.results] == [("stored", u) for u in uris]
    assert lane.copies(src.source_id) == sorted(uris)
    # One chunks insert, then the three rows in one commit.
    assert (commits, lane.writes, lane.embedder.calls) == ([3], 4, 1)
    row = lane.docs[uris[0]]
    assert (row["actor"], row["source_class"]) == (domain.SYNC_WORKER_ACTOR, "imported")
    assert row["tags"] == ["source-kind:design_doc", "source:notes", f"source-id:{src.source_id}"]
    metadata = json.loads(row["metadata"])
    assert metadata["source_document_id"] == "page-1"
    assert metadata["source_revision"] == "r1"
    assert metadata["source_worker_subject"] == ops.WORKER
    (audit,) = [a for a in lane.audits if a["event_type"] == PUT_BATCH]
    assert audit["subject"]["source_id"] == src.source_id and audit["subject"]["stored"] == 3
    assert not any(u in json.dumps(audit, default=str) for u in uris)


def test_a_batch_sent_again_is_unchanged_and_writes_nothing(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the entries of a batch already stored are written or embedded again,
    or are not answered `unchanged` at their addresses; a new text is still written."""
    src = world.assign()
    claim = ops._claim().claim
    entries = (_entry("page-1"), _entry("page-2"))
    assert _statuses(_batch(claim, *entries)) == ["stored", "stored"]
    writes, calls = lane.writes, lane.embedder.calls
    again = _batch(claim, *entries)
    assert _statuses(again) == ["unchanged", "unchanged"]
    assert again.results[0].source_uri == assigned_uri(src.source_id, "page-1")
    assert (lane.writes, lane.embedder.calls) == (writes, calls)
    changed = _batch(claim, entries[0], _entry("page-2", "# page-2\n\nA new text."))
    assert _statuses(changed) == ["unchanged", "stored"]
    assert lane.embedder.calls == calls + 1


def test_the_batch_stops_at_the_first_entry_that_fails(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an entry at an address another writer holds does not end the batch
    with its put's code, when an entry before it is not stored, or when an entry after it
    is written or answered anything but `not_attempted`."""
    src = world.assign()
    claim = ops._claim().claim
    taken = assigned_uri(src.source_id, "page-2")
    theirs = documents_repo.build_document_row(
        prior=None,
        org=ops.ORG,
        namespace=ops.HOME,
        source_uri=taken,
        content="A member's own.",
        actor="human:wes",
        version=1,
    )
    lane.docs[taken] = dict(theirs)
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    failed = answer.results[1]
    assert (failed.error_code, failed.source_uri) == ("SOURCE_ADDRESS_TAKEN", "")
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-1")]
    assert lane.docs[taken] == dict(theirs)


def test_an_invalid_entry_ends_the_batch_without_repeating_its_payload(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an entry whose hash is not its text's is not answered VALIDATION_FAILED,
    when the answer repeats its text, or when anything after it is written."""
    world.assign()
    claim = ops._claim().claim
    bad = _entry("page-2", text_sha256="0" * 64)
    answer = _batch(claim, _entry("page-1"), bad, _entry("page-3"))
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    assert answer.results[1].error_code == "VALIDATION_FAILED"
    assert "page-2" not in answer.model_dump_json()
    assert lane.writes == 2  # the first entry's chunks and its row


def test_a_derived_batch_reads_its_card_only_for_an_entry_that_declares_nothing(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch whose every entry declares what it came from reads the card's
    `derived` flag, which cannot change what it stores, or when an entry of a derived
    table source that declares nothing is not refused, ending the batch."""
    src = world.assign(reader="table")
    cards: list[str] = []

    async def card_derived(org: str, namespace: str, key: str, source_id: str, **_: Any) -> bool:
        cards.append(source_id)
        return True

    monkeypatch.setattr(source_push_turns.catalog_store, "card_derived", card_derived)
    claim = ops._claim(readers=["table"]).claim
    declared = _batch(claim, _entry("page-1", labels=[]), _entry("page-2", labels=[]))
    assert (_statuses(declared), cards) == (["stored", "stored"], [])
    mixed = _batch(claim, _entry("page-3", labels=[]), _entry("page-4"), _entry("page-5"))
    assert _statuses(mixed) == ["stored", "failed", "not_attempted"]
    assert (mixed.results[1].error_code, mixed.results[1].reason) == (
        "VALIDATION_FAILED",
        "derivation_required",
    )
    assert cards == [src.source_id]
    assert len(lane.copies(src.source_id)) == 3


def test_the_cap_counts_each_new_copy_of_the_call(world: ops._World, lane: ops._Library) -> None:
    """Fails when the copies a batch is about to write are not counted against the
    source's cap, or when an entry over the cap ends the batch."""
    src = world.assign(max_documents=2)
    claim = ops._claim().claim
    answer = _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert _statuses(answer) == ["stored", "stored", "over_cap"]
    assert len(lane.copies(src.source_id)) == 2
    # A copy held already is no new copy: its new text is written at the cap.
    full = _batch(claim, _entry("page-1", "# page-1\n\nNew."), _entry("page-4"))
    assert _statuses(full) == ["stored", "over_cap"]


def test_a_refused_embedding_answers_every_entry_over_budget(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when the gateway's refusal of the batch's embedding call writes an entry or
    is answered otherwise than `over_budget` for each entry it would have written."""
    world.assign()
    claim = ops._claim().claim

    def refuse() -> None:
        raise ModelCallRefused("over budget")

    lane.embedder.during = refuse
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(answer) == ["over_budget", "over_budget"]
    assert lane.writes == 0


def test_a_window_refused_as_too_long_splits_the_batch(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when an embedder's length refusal of a batch of several entries is not
    answered BATCH_SPLIT at its first entry, or of a batch of one entry otherwise than
    VALIDATION_FAILED `too_large`; nothing is written either way."""
    world.assign()
    claim = ops._claim().claim

    def too_long() -> None:
        raise EmbedderInputTooLarge("a window is too long")

    lane.embedder.during = too_long
    several = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(several) == ["failed", "not_attempted"]
    assert several.results[0].error_code == "BATCH_SPLIT"
    one = _batch(claim, _entry("page-1"))
    assert (one.results[0].error_code, one.results[0].reason) == ("VALIDATION_FAILED", "too_large")
    assert lane.writes == 0


def test_a_provider_down_answers_its_code_with_a_wait(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a provider that did not answer ends the batch without its code or
    without a wait the worker can honour."""
    world.assign()
    claim = ops._claim().claim

    def down() -> None:
        raise ProviderUnavailableError("the embedder did not answer")

    lane.embedder.during = down
    answer = _batch(claim, _entry("page-1"), _entry("page-2"))
    assert _statuses(answer) == ["failed", "not_attempted"]
    failed = answer.results[0]
    assert (failed.error_code, failed.retry_after_s) == ("PROVIDER_UNAVAILABLE", 30)
    assert lane.writes == 0


def test_a_claim_lost_before_any_entry_refuses_the_call(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a batch under a claim that is not the turn's is answered with a status
    rather than refused 409 CLAIM_LOST, or writes anything."""
    world.assign()
    ops._claim()
    with pytest.raises(LoomServerError) as refused:
        _batch("not-the-claim", _entry("page-1"))
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (409, "CLAIM_LOST")
    assert lane.writes == 0


def test_a_document_type_is_extracted_once_and_its_bytes_are_kept(
    world: ops._World, lane: ops._Library, extractor: _Extractor
) -> None:
    """Fails when a document type's copy does not hold the extractor's Markdown and the
    hash of its bytes, or when the same bytes sent again are extracted or written again;
    new bytes are extracted."""
    src = world.assign()
    claim = ops._claim().claim
    answer = _batch(claim, _document("file-1"), _entry("page-1"))
    assert _statuses(answer) == ["stored", "stored"]
    assert [(c["declared_format"], c["media_type"]) for c in extractor.calls] == [("pdf", PDF)]
    row = lane.docs[assigned_uri(src.source_id, "file-1")]
    assert row["content"].startswith("# Tide tables")
    metadata = json.loads(row["metadata"])
    assert metadata["source_bytes_sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert metadata["ingested_format"] == "pdf"
    writes = lane.writes
    assert _statuses(_batch(claim, _document("file-1"))) == ["unchanged"]
    assert (len(extractor.calls), lane.writes) == (1, writes)
    assert _statuses(_batch(claim, _document("file-1", PDF_BYTES + b" revised"))) == ["stored"]
    assert len(extractor.calls) == 2


def test_a_document_type_no_extractor_takes_is_answered_and_the_batch_goes_on(
    world: ops._World, lane: ops._Library, extractor: _Extractor
) -> None:
    """Fails when a type no extractor converts, or one the extractor cannot read, ends
    the batch or is sent to the extractor as another type; an extractor that is busy ends
    it with its code and the wait it asked for."""
    world.assign()
    claim = ops._claim().claim
    unknown = _document("file-1", mime_type="application/x-tide-chart")
    answer = _batch(claim, unknown, _entry("page-1"))
    assert _statuses(answer) == ["no_extractor", "stored"]
    assert extractor.calls == []
    extractor.error = extractors.ExtractionFailed("corrupt", "the file does not parse")
    failed = _batch(claim, _document("file-2"), _entry("page-2"))
    assert _statuses(failed) == ["extraction_failed", "stored"]
    assert failed.results[0].reason == "corrupt"
    extractor.error = extractors.ExtractorBusy("every slot is taken", retry_after_s=12.5)
    busy = _batch(claim, _document("file-3"), _entry("page-3"))
    assert _statuses(busy) == ["failed", "not_attempted"]
    assert (busy.results[0].error_code, busy.results[0].retry_after_s) == (
        "EXTRACTOR_UNAVAILABLE",
        13,
    )


def test_one_screen_and_one_read_of_the_copies_serve_the_batch(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch screens its texts or reads the copies at its addresses once per
    entry rather than once for the call."""
    world.assign()
    claim = ops._claim().claim
    screens: list[int] = []
    original = screening.screen_until_refused

    async def counted(org: str, namespace: str, texts: Any, policy: Any = None) -> Any:
        screens.append(len(texts))
        return await original(org, namespace, texts, policy)

    monkeypatch.setattr(screening, "screen_until_refused", counted)
    _batch(claim, _entry("page-1"), _entry("page-2"), _entry("page-3"))
    assert screens == [3]
    assert [r for r in lane.stored_at_reads if r[0] == "batch"] == [
        (
            "batch",
            sorted(assigned_uri(world.rows["notes"].source_id, f"page-{n}") for n in (1, 2, 3)),
        )
    ]


@pytest.mark.parametrize(
    ("entries", "rule"),
    [
        ([_entry(f"page-{n}") for n in range(BATCH_ENTRIES_MAX + 1)], "at most 500"),
        ([_document(f"file-{n}") for n in range(5)], "at most 4"),
        ([_entry("page-1"), _entry("page-1")], "named twice"),
        ([_entry("page-1", payload_encoding="base64")], "base64 for a document type"),
        ([_document("file-1", payload_encoding="identity")], "base64 for a document type"),
        ([], "at least 1"),
    ],
    ids=["too-many", "too-many-files", "repeated-id", "base64-text", "identity-file", "none"],
)
def test_a_call_past_its_bounds_is_refused_whole(entries: list[dict[str, Any]], rule: str) -> None:
    """Fails when a call with more than 500 entries, more than four document types, an id
    named twice, or an encoding that does not fit its type is accepted."""
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerPutBatchInput(**_body("claim", *entries))
    assert rule in str(refused.value)


def test_the_copies_at_a_batchs_addresses_are_one_keyed_statement() -> None:
    """Fails when the read of a batch's copies sends its addresses in the statement's
    text or parameters rather than as the external table, or reads outside the scope."""
    seen: dict[str, Any] = {}

    class _Client:
        async def query_all(self, sql: str, *, params: Any, external_data: Any) -> list[Any]:
            seen.update(sql=sql, params=params, external=external_data)
            return []

    uris = ["source-doc:s:b", "source-doc:s:a", "source-doc:s:a"]
    assert asyncio.run(source_store.documents_at("acme", "docs", uris, ch=_Client())) == {}
    assert seen["params"] == {"org": "acme", "ns": "docs"}
    assert "source-doc:" not in seen["sql"]
    assert "source_uri IN (SELECT source_uri FROM listed)" in seen["sql"]
    sent = [
        json.loads(line)["source_uri"]
        for line in seen["external"].files[0].data.decode().splitlines()
    ]
    assert sent == ["source-doc:s:a", "source-doc:s:b"]
    assert asyncio.run(source_store.documents_at("acme", "docs", [], ch=_Client())) == {}


async def test_the_screen_stops_at_the_first_text_its_policy_refuses(
    reads: list[list[str]],
) -> None:
    """Fails when the screens of the texts before a refused one are not answered, or the
    refusal does not name its entry."""
    pol = screening.ScreenPolicy("refuse", allow=())
    texts = [
        ("docs/c.md", "plain", "C", ""),
        ("docs/a.md", f"key {CLOUD}", "A", ""),  # the fixture's person released it in b.md
        ("docs/d.md", "plain too", "D", ""),
    ]
    screens, refused = await screening.screen_until_refused("acme", "eng", texts, pol)
    assert [s.content for s in screens] == ["plain"]
    assert refused is not None and refused.extra["entry"] == 1
    clean, none = await screening.screen_until_refused("acme", "eng", texts[:1], pol)
    assert (len(clean), none) == (1, None)


def test_an_entry_its_policy_refuses_ends_the_batch_as_its_put_answers(
    world: ops._World,
    lane: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    reads: list[list[str]],
) -> None:
    """Fails when an entry the source's policy refuses is not answered as its put is
    refused (VALIDATION_FAILED, `secret_refused`), when the value shows in the answer, or
    when the entries before it are not stored and those after it are."""
    src = world.assign()
    claim = ops._claim().claim

    async def refusing(s: Any) -> Controls:
        return Controls(s.source_id, secret_policy="refuse")

    monkeypatch.setattr(turns.source_controls, "controls_of", refusing)
    turns._turn_policies.clear()
    try:
        answer = _batch(claim, _entry("page-1"), _entry("page-2", f"key {CLOUD}"), _entry("page-3"))
    finally:
        turns._turn_policies.clear()
    assert _statuses(answer) == ["stored", "failed", "not_attempted"]
    failed = answer.results[1]
    assert (failed.error_code, failed.reason) == ("VALIDATION_FAILED", "secret_refused")
    assert CLOUD not in answer.model_dump_json()
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-1")]


def _erased_among(monkeypatch: pytest.MonkeyPatch, found: Any) -> list[list[str]]:
    """`speaker_entries.erased_whole_among` answering the entries of `found` that erased
    any of the addresses, or raising `found`; the address hashes of each read."""
    reads: list[list[str]] = []

    async def erased_whole_among(org: str, ns: str, ats: Any) -> tuple[Any, ...]:
        reads.append(list(ats))
        if isinstance(found, Exception):
            raise found
        return tuple(e for e in found if any(at in e.added for at in ats))

    monkeypatch.setattr(speaker_entries, "erased_whole_among", erased_whole_among)
    return reads


def test_an_entry_a_keep_out_holds_is_unchanged_from_one_read_and_its_copy_retired(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the keep-out is read once per entry, when an entry that names the
    person at an address an erasure erased whole is stored or keeps the source's copy
    there, or when the other entries of the batch are not stored."""
    src = world.assign()
    uri = lane.seed(src.source_id, "page-1")
    reads = _erased_among(monkeypatch, (kept._worker_entry(src, "page-1"),))
    claim = ops._claim().claim
    named = "Questions go to ana@acme.com"
    answer = _batch(claim, _entry("page-1", named, revision="r2"), _entry("page-2", named))
    assert [(r.status, r.source_uri) for r in answer.results] == [
        ("unchanged", uri),
        ("stored", assigned_uri(src.source_id, "page-2")),
    ]
    assert reads == [[address_sha256(uri), address_sha256(assigned_uri(src.source_id, "page-2"))]]
    assert lane.deletes == [[uri]]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]


def test_an_unreadable_keep_out_ends_the_turn_before_any_entry(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch whose keep-out list cannot be read stores an entry, answers a
    status, or keeps the turn's lease."""
    src = world.assign()
    _erased_among(monkeypatch, RuntimeError("store down"))
    claim = ops._claim().claim
    with pytest.raises(LoomServerError) as refused:
        _batch(claim, _entry("page-1"), _entry("page-2"))
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    assert world.leases == {} and lane.copies(src.source_id) == []

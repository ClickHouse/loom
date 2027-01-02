"""`content_documents`' pure parts: a row's text as segments, an original's sealed parts,
the error each refusal answers and the refused rows a batch answers, the commits it refuses
before any read, and a row's times kept to the second.

`insert_many` with no store: a live text the suites' admission does not name, an unfinished
erasure, a moved head, a held document and a call past the documents limit each refuse the
whole call before anything is sent, as main refuses them; the originals are read and a
removal's governance records written once the checks passed, before the batch; and a refusal
the writer meets after the checks comes back by row, the one of `insert_one` raised.

A move's copy, its take-back, a restore's write-back and its undo, a move's originals and a
sync state, each against fakes of its reads and of the writer; a carry of several versions,
one batch onto any version but a withdrawn or taken-back one; and the stored rows of a
per-document table, opened under their version's key, less those of a version with none."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

import pytest

from server.core import content_directory, governance_journal
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
    QuotaExceededError,
    RateLimitedError,
)
from server.core.pg_cursors import Row
from server.knowledge.app import content_documents, content_quotas, content_writer
from server.knowledge.app.content_documents import Text
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, SourceKey, doc_address
from server.knowledge.domain.document_gate import NO_NEW_TEXT, DocumentAdmission
from server.knowledge.domain.extract.artifact import Locator
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import REASONS, ChunkMark, HiddenSpan, passage_sha256
from server.knowledge.domain.legal_holds import PRESERVED, unreadable_message
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import (
    erasure_hold,
    shard_carried,
    shard_originals,
    shard_segments,
    shard_sync,
    source_keys,
)
from server.knowledge.store.documents import NO_ORIGINAL, build_document_row
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved

DIRECTORY = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=1,
    models=("m",),
)
TEXT = "first part. second part."


def _write(uri: str, text: str = "the plan") -> Entry:
    segment = Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)
    return Entry(
        uri, Op.WRITE, segments=(segment,), contexts=("",), group=namespace_group(11, DIRECT)
    )


def _delete(uri: str) -> Entry:
    return Entry(uri, Op.DELETE, over=Read(5, 9), content_version=5)


def test_a_rows_text_is_cut_at_its_chunks_windows_with_its_hidden_passages() -> None:
    chunks = [Chunk(idx=0, text="first part. "), Chunk(idx=1, text="second part.", char_start=12)]
    span = HiddenSpan(passage_sha256(TEXT[12:18]), min(REASONS), "", 12, 18)
    hidden = json.dumps([span.to_dict()])
    found = content_documents.text_segments({"content": TEXT, "hidden_json": hidden}, Text(chunks))
    assert [(s.chunk, s.start, s.window_end) for s in found] == [(0, 0, 12), (1, 12, 24)]
    assert "".join(s.text for s in found) == TEXT
    assert [(p.start, p.end) for s in found for p in s.spans] == [(12, 18)]


def test_a_files_text_is_cut_at_its_blocks_and_a_text_holds_one_cut() -> None:
    blocks = [
        StructuralChunk(
            idx=i,
            text=t,
            block_ids=(f"b{i}",),
            block_type="paragraph",
            section_path=("Plan",),
            locator=Locator(char_start=start, char_end=start + len(t)),
            context=f"context {i}",
        )
        for i, (t, start) in enumerate([("first part.", 0), ("second part.", 12)])
    ]
    text = Text(blocks=blocks)
    found = content_documents.text_segments({"content": TEXT}, text)
    assert [(s.chunk, s.start) for s in found] == [(0, 0), (1, 12)]
    assert text.contexts == ("context 0", "context 1")
    with pytest.raises(ValueError):
        Text()
    with pytest.raises(ValueError):
        Text([Chunk(idx=0, text=TEXT)], blocks)


@pytest.mark.parametrize(
    ("title", "noise"), [("Planner sync notes 2026-09-24", True), ("Plan", False)]
)
def test_a_segment_carries_its_sections_noise_label_as_main_labels_its_chunk(
    title: str, noise: bool
) -> None:
    """A section a meeting's notes only talk over is noise, as main's chunk rows label it."""
    body = "Talked about the fallback list."
    row = {"content": body, "title": title, "metadata": "{}"}
    [segment] = content_documents.text_segments(
        row, Text([Chunk(idx=0, text=body, section_path=("Fallbacks",))])
    )
    assert segment.noise is noise


def test_an_original_is_sealed_in_parts_each_opening_at_its_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(content_documents, "ORIGINAL_PART_BYTES", 4)
    _, sealing = content_seal.subkeys(SourceKey(b"\x07" * 32))
    data = b"0123456789"
    row = {"agent": "uploader", "user_id": "ann"}
    rows = content_documents.original_rows(data, sealing, 7, 11, row)
    sha = hashlib.sha256(data).hexdigest()
    assert [(r["sha256"], r["hold_no"], r["part"], r["size"]) for r in rows] == [
        (sha, 0, n, 10) for n in range(3)
    ]
    assert {(r["agent"], r["user_id"], r["session_id"]) for r in rows} == {("uploader", "ann", "-")}
    opened = [
        content_seal.open_original(
            r["data"], sealing, content_seal.original_place(7, 11, sha, 0, r["part"])
        )
        for r in rows
    ]
    assert opened == [b"0123", b"4567", b"89"]
    with pytest.raises(content_seal.SealBroken):
        content_seal.open_original(
            rows[1]["data"], sealing, content_seal.original_place(7, 11, sha, 0, 0)
        )


def test_an_empty_original_is_one_empty_part() -> None:
    _, sealing = content_seal.subkeys(SourceKey(b"\x07" * 32))
    [row] = content_documents.original_rows(b"", sealing, 7, 11, {})
    assert (row["part"], row["size"]) == (0, 0)


@pytest.mark.parametrize(
    ("entry", "message"),
    [(_delete("doc://a"), PRESERVED["delete"]), (_write("doc://a"), PRESERVED["retag"])],
)
def test_a_held_entry_answers_423_worded_by_what_it_would_do(entry: Entry, message: str) -> None:
    held = content_documents._error(DIRECTORY, entry, Refusal.HELD)
    assert isinstance(held, LegalHoldError) and held.status_code == 423
    assert held.message == message
    assert held.extra == {
        "namespace": "team",
        "source_uri": "doc://a",
        "held": ["doc://a"],
        "held_count": 1,
    }


@pytest.mark.parametrize(
    ("entry", "verb"), [(_delete("doc://a"), "delete"), (_write("doc://a"), "retag")]
)
def test_unread_holds_answer_503_worded_by_what_the_entry_would_do(entry: Entry, verb: str) -> None:
    unread = content_documents._error(DIRECTORY, entry, Refusal.HOLDS_UNREADABLE)
    assert isinstance(unread, HoldsUnreadableError)
    assert unread.message == unreadable_message(verb)


@pytest.mark.parametrize(
    ("refusal", "raised"),
    [
        (Refusal.ERASED, DocumentErased),
        (Refusal.MOVED, HeadMoved),
        (Refusal.CONFLICT, HeadMoved),
        (Refusal.ABSENT, HeadMoved),
    ],
)
def test_each_other_refusal_answers_as_the_postgres_commit_does(
    refusal: Refusal, raised: type[Exception]
) -> None:
    assert isinstance(content_documents._error(DIRECTORY, _write("doc://a"), refusal), raised)


async def test_a_commit_answers_each_refused_row_beside_the_rows_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch whose second row a hold refuses leaves the first written: the answer names
    the held row alone, by its address, with that row's refusal."""

    async def submit(_entry: Directory, entries: list[Entry]) -> list[Refusal | None]:
        return [None, Refusal.HELD, None]

    monkeypatch.setattr(content_writer, "submit", submit)
    entries = [_write("doc://a"), _delete("doc://b"), _write("doc://c")]
    refused = await content_documents._submit(DIRECTORY, entries)
    assert list(refused) == ["doc://b"]
    assert isinstance(refused["doc://b"], LegalHoldError)
    assert refused["doc://b"].extra["held"] == ["doc://b"]


@pytest.fixture
def _quotas() -> Iterator[None]:
    """The org's usage as this process read it, none before and after."""
    content_quotas._orgs.clear()
    yield
    content_quotas._orgs.clear()


def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        content_quotas,
        "limits",
        lambda _org: cm.Limits(documents=3, stored_bytes=100, written_bytes_per_hour=50),
    )


@pytest.mark.usefixtures("_quotas")
@pytest.mark.parametrize(
    ("refusal", "unit", "limit", "usage", "adding"),
    [
        (Refusal.QUOTA_DOCUMENTS, "documents", 3, 3, 1),
        (Refusal.QUOTA_STORED_BYTES, "stored_bytes", 100, 96, 8),
    ],
)
def test_a_quota_refusal_answers_409_with_its_unit_limit_usage_and_what_it_adds(
    monkeypatch: pytest.MonkeyPatch,
    refusal: Refusal,
    unit: str,
    limit: int,
    usage: int,
    adding: int,
) -> None:
    _limits(monkeypatch)
    content_quotas.seed("acme", cm.Usage(documents=3, stored_bytes=96, written_bytes=45))
    refused = content_documents._error(DIRECTORY, _write("doc://a"), refusal)
    assert isinstance(refused, QuotaExceededError) and refused.status_code == 409
    found: dict[str, Any] = refused.extra
    assert (found["unit"], found["limit"], found["usage"], found["adding"]) == (
        unit,
        limit,
        usage,
        adding,
    )
    assert refused.message == (
        f"adding {adding} more to the {usage} this org holds would pass its limit of {limit} "
        f"{unit}: delete some, or ask a platform admin to raise the limit"
    )


@pytest.mark.usefixtures("_quotas")
def test_a_quota_refusal_names_no_usage_this_process_never_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer on another process refused the entry: this one has no count of the org to
    answer with, and keeps none after answering."""
    _limits(monkeypatch)
    refused = content_documents._error(DIRECTORY, _write("doc://a"), Refusal.QUOTA_DOCUMENTS)
    assert isinstance(refused, QuotaExceededError)
    assert "usage" not in refused.extra
    assert refused.message.startswith("adding 1 more would pass this org's limit of 3 documents")
    assert (refused.extra["limit"], refused.extra["adding"]) == (3, 1)
    assert content_quotas._orgs.get("acme") is None


@pytest.mark.usefixtures("_quotas")
@pytest.mark.parametrize("seeded", [True, False])
def test_the_hourly_bytes_answer_429_with_a_wait_until_the_hour_turns(
    monkeypatch: pytest.MonkeyPatch, seeded: bool
) -> None:
    _limits(monkeypatch)
    if seeded:
        content_quotas.seed("acme", cm.Usage(documents=3, stored_bytes=96, written_bytes=45))
    refused = content_documents._error(DIRECTORY, _write("doc://a"), Refusal.QUOTA_WRITTEN_BYTES)
    assert isinstance(refused, RateLimitedError) and refused.status_code == 429
    found: dict[str, Any] = refused.extra
    assert (found["reason"], found["limit"], found["adding"]) == ("written_bytes_per_hour", 50, 8)
    assert found.get("usage") == (45 if seeded else None)
    assert 1 <= found["retry_after_s"] <= 3600
    assert refused.headers() == {"Retry-After": str(found["retry_after_s"])}
    assert "retry once the hour turns" in refused.message


def test_a_head_past_the_one_read_or_a_change_of_no_read_version_is_moved() -> None:
    assert content_documents._acted_on("doc://a", {"doc://a": 5}) == 5
    with pytest.raises(HeadMoved):
        content_documents._acted_on("doc://a", {})


@pytest.mark.parametrize(
    ("rows", "extra"),
    [
        (
            [
                {"org": "acme", "namespace": "team", "source_uri": "doc://a"},
                {"org": "acme", "namespace": "other", "source_uri": "doc://b"},
            ],
            {},
        ),
        (
            [
                {"org": "acme", "namespace": "team", "source_uri": "doc://a"},
                {"org": "acme", "namespace": "team", "source_uri": "doc://a"},
            ],
            {},
        ),
        (
            [{"org": "acme", "namespace": "team", "source_uri": "doc://a"}],
            {"originals": {"doc://a": b"bytes"}},
        ),
        (
            [{"org": "acme", "namespace": "team", "source_uri": "doc://a"}],
            {"carried": {"doc://a": {"datasets": []}}},
        ),
        ([], {"sync": ({"source_id": "s", "entry": "e"},)}),
    ],
)
async def test_a_commit_of_two_namespaces_a_source_twice_rows_with_no_text_or_no_rows_is_refused(
    rows: list[dict[str, Any]], extra: dict[str, Any]
) -> None:
    """A turn's sync entries with no row are `sync_turn`'s, never dropped."""
    with pytest.raises(ValueError):
        await content_documents.commit(rows, over={}, **extra)


async def test_a_turn_with_no_document_row_sends_its_sync_entries_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Entry] = []

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def submit(_entry: Directory, entries: list[Entry]) -> list[Refusal | None]:
        sent.extend(entries)
        return [None] * len(entries)

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_writer, "submit", submit)
    turn = ({"source_id": "s-1", "map": "files", "entry": "f", "member": "doc://a"},)
    await content_documents.sync_turn("acme", "team", turn)
    [alone] = sent
    assert (alone.op, alone.sync, alone.source_uri) == (Op.SYNC, turn, "sync:s-1")
    await content_documents.sync_turn("acme", "team", ())
    assert len(sent) == 1


def test_a_rows_times_are_kept_to_the_second_as_mains_head_keeps_them() -> None:
    """Fails when a shard head keeps the microseconds of a time main's head stores to the
    second (`pg_documents.encode_row`), which the cutover copies."""
    at = datetime(2026, 1, 2, 3, 4, 5, 678901)
    stored = content_documents._as_stored(_doc("doc://a", ingested_at=at, hidden_visible_at=None))
    assert stored == _doc("doc://a", ingested_at=at.replace(microsecond=0), hidden_visible_at=None)
    assert cc.sealed_fields(stored)["ingested_at"] == "2026-01-02T03:04:05"


def _doc(uri: str, sha: str = "sha-a", **fields: Any) -> dict[str, Any]:
    row = {"org": "acme", "namespace": "team", "source_uri": uri, "content_sha256": sha}
    return {"superseded_at": None, **row, **fields}


def _row(uri: str, text: str = "the plan", **fields: Any) -> dict[str, Any]:
    """A document row as main's writers build it."""
    author = {"agent": "a", "user_id": "ann", "session_id": "s", "actor": "user:ann"}
    return dict(
        build_document_row(
            prior=None,
            org="acme",
            namespace="team",
            source_uri=uri,
            content=text,
            title=uri,
            revision=1,
            version=10,
            source_class="imported",
            **author,
            **fields,
        )
    )


def _gone(uri: str) -> dict[str, Any]:
    return _row(uri, "", superseded_at=datetime(2026, 1, 2, 3, 4, 5))


def _head(uri: str, version: int = 5, tags: tuple[str, ...] = ("source:drive",)) -> StoredHead:
    return StoredHead(doc_address(uri), version, 9, "live", 1, "", (), tags, MappingProxyType({}))


class _Held:
    """Legal holds that keep `uris`."""

    def __init__(self, *uris: str) -> None:
        self.uris = set(uris)

    def covers(self, _names: frozenset[str], uri: str) -> bool:
        return uri in self.uris


@dataclass
class Shard:
    """The namespace's shard as `insert_many` reads and writes it: its stored heads, its
    holds (None: unreadable) and each address the batch refuses; and what the write did, in
    order."""

    heads: dict[str, StoredHead] = field(default_factory=dict)
    holds: _Held | None = field(default_factory=_Held)
    refusals: dict[str, Refusal] = field(default_factory=dict)
    done: list[tuple[str, Any]] = field(default_factory=list)

    def steps(self) -> list[str]:
        return [step for step, _ in self.done]

    def sent(self) -> list[Entry]:
        return [e for step, entries in self.done if step == "submit" for e in entries]


@pytest.fixture
def shard(monkeypatch: pytest.MonkeyPatch, _quotas: None) -> Shard:
    found = Shard()

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def stored(_entry: Directory, uris: list[str]) -> dict[bytes, list[StoredHead]]:
        found.done.append(("heads", uris))
        return {doc_address(u): [found.heads[u]] for u in uris if u in found.heads}

    async def sources(_org: str, _namespace: str) -> cc.Sources:
        return cc.Sources()

    async def sealing_key(_entry: Directory) -> content_seal.SealingKey:
        return content_seal.subkeys(SourceKey(b"\x07" * 32))[1]

    async def hold(org: str, namespace: str, *, what: str) -> None:
        found.done.append(("erasure", (org, namespace, what)))

    async def holds(_entry: Directory) -> _Held | None:
        found.done.append(("holds", None))
        return found.holds

    async def prime(_org: str) -> None:
        found.done.append(("quotas", None))

    async def record_pending() -> None:
        found.done.append(("record", None))

    async def submit(_entry: Directory, entries: list[Entry]) -> list[Refusal | None]:
        found.done.append(("submit", entries))
        return [found.refusals.get(e.source_uri) for e in entries]

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_documents, "_stored", stored)
    monkeypatch.setattr(cutover_store, "sources", sources)
    monkeypatch.setattr(content_documents, "_sealing_key", sealing_key)
    monkeypatch.setattr(erasure_hold, "hold", hold)
    monkeypatch.setattr(content_documents, "_holds", holds)
    monkeypatch.setattr(content_quotas, "prime", prime)
    monkeypatch.setattr(governance_journal, "record_pending", record_pending)
    monkeypatch.setattr(content_writer, "submit", submit)
    _limits(monkeypatch)
    content_quotas.seed("acme", cm.Usage(documents=1))
    return found


def _texts(*uris: str) -> dict[str, Text]:
    return {u: Text([Chunk(idx=0, text="the plan", context="")]) for u in uris}


async def test_a_live_text_the_suites_did_not_admit_refuses_the_call_before_anything_is_sent(
    shard: Shard,
) -> None:
    admitted = DocumentAdmission("acme", "team", frozenset({("doc://a", "sha-a")}))
    with pytest.raises(BackendUnavailableError):
        await content_documents.insert_many(
            [_doc("doc://a"), _doc("doc://c", "sha-c")], admission=admitted, over={}
        )
    assert shard.steps() == ["heads"]


async def test_an_unfinished_erasure_refuses_the_call_before_the_batch(
    monkeypatch: pytest.MonkeyPatch, shard: Shard
) -> None:
    async def held(org: str, namespace: str, *, what: str) -> None:
        raise erasure_hold.write_refused(whole_namespace=True)

    monkeypatch.setattr(erasure_hold, "hold", held)
    row = _row("doc://a")
    with pytest.raises(ErasureUnfinished):
        await content_documents.insert_many(
            [row], admission=_admitted(row), over={}, texts=_texts("doc://a")
        )
    assert shard.steps() == ["heads"]


def _admitted(*rows: dict[str, Any]) -> DocumentAdmission:
    pairs = frozenset((str(r["source_uri"]), str(r["content_sha256"])) for r in rows)
    return DocumentAdmission("acme", "team", pairs)


async def test_a_held_tombstone_refuses_the_whole_call_naming_each_held_one(
    shard: Shard,
) -> None:
    """Fails when the unheld tombstone is sent: main's `_refuse_held` refuses the whole call
    before anything is written."""
    shard.heads = {u: _head(u) for u in ("doc://a", "doc://b", "doc://c")}
    shard.holds = _Held("doc://a", "doc://c")
    with pytest.raises(LegalHoldError) as held:
        await content_documents.insert_many(
            [_gone("doc://a"), _gone("doc://b"), _gone("doc://c")],
            admission=NO_NEW_TEXT,
            over={"doc://a": 5, "doc://b": 5, "doc://c": 5},
        )
    assert held.value.message == PRESERVED["delete"]
    assert held.value.extra == {
        "namespace": "team",
        "source_uri": "doc://a",
        "held": ["doc://a", "doc://c"],
        "held_count": 2,
    }
    assert "submit" not in shard.steps() and "record" not in shard.steps()


@pytest.mark.parametrize(
    ("other", "read", "erasing"),
    [
        (_row("doc://n"), {}, False),  # a live row the suites did not admit: 503
        (_gone("doc://b"), {"doc://b": 4}, False),  # a moved head: HeadMoved
        (_gone("doc://b"), {"doc://b": 5}, True),  # an unfinished erasure: ErasureUnfinished
    ],
    ids=["unadmitted", "moved", "erasure"],
)
async def test_a_held_tombstone_is_refused_before_the_calls_other_refusals(
    monkeypatch: pytest.MonkeyPatch,
    shard: Shard,
    other: dict[str, Any],
    read: dict[str, int],
    erasing: bool,
) -> None:
    """Fails when the call answers its other refusal: main refuses a held tombstone before
    its admission check and before its commit reads the erasures and the heads
    (`documents._refuse_held`)."""

    async def erasure(org: str, namespace: str, *, what: str) -> None:
        raise erasure_hold.write_refused(whole_namespace=True)

    if erasing:
        monkeypatch.setattr(erasure_hold, "hold", erasure)
    shard.heads = {u: _head(u) for u in ("doc://a", "doc://b")}
    shard.holds = _Held("doc://a")
    with pytest.raises(LegalHoldError) as held:
        await content_documents.insert_many(
            [_gone("doc://a"), other], admission=NO_NEW_TEXT, over={"doc://a": 5, **read}
        )
    assert (held.value.message, held.value.extra["held"]) == (PRESERVED["delete"], ["doc://a"])
    assert "submit" not in shard.steps()


async def test_a_dropped_source_tag_a_hold_keeps_refuses_the_whole_call(shard: Shard) -> None:
    """Fails when the other row is sent: the writer alone would refuse the held row by
    itself."""
    shard.heads = {"doc://a": _head("doc://a")}
    shard.holds = _Held("doc://a")
    rows = [_row("doc://a"), _row("doc://b")]
    with pytest.raises(LegalHoldError) as held:
        await content_documents.insert_many(
            rows,
            admission=_admitted(*rows),
            over={"doc://a": 5},
            texts=_texts("doc://a", "doc://b"),
        )
    assert (held.value.message, held.value.extra["held"]) == (PRESERVED["retag"], ["doc://a"])
    assert "submit" not in shard.steps()


async def test_unread_holds_refuse_a_call_that_deletes_and_a_call_that_adds_reads_none(
    shard: Shard,
) -> None:
    shard.heads = {"doc://a": _head("doc://a")}
    shard.holds = None
    with pytest.raises(HoldsUnreadableError) as unread:
        await content_documents.insert_many(
            [_gone("doc://a")], admission=NO_NEW_TEXT, over={"doc://a": 5}
        )
    assert unread.value.message == unreadable_message("delete")
    assert "submit" not in shard.steps()
    shard.done.clear()
    row = _row("doc://new")
    await content_documents.insert_many(
        [row], admission=_admitted(row), over={}, texts=_texts("doc://new")
    )
    assert "holds" not in shard.steps() and "submit" in shard.steps()


async def test_a_call_past_the_documents_limit_is_refused_whole_as_main_counts_it(
    shard: Shard,
) -> None:
    """Fails when one of the two new documents is sent: with one left of the org's three,
    main's commit refuses both, adding 2."""
    shard.heads = {"doc://a": _head("doc://a")}
    content_quotas.seed("acme", cm.Usage(documents=2))
    rows = [_row("doc://b"), _row("doc://c")]
    with pytest.raises(QuotaExceededError) as refused:
        await content_documents.insert_many(
            rows, admission=_admitted(*rows), over={}, texts=_texts("doc://b", "doc://c")
        )
    found = refused.value.extra
    assert (found["unit"], found["limit"], found["usage"], found["adding"]) == (
        "documents",
        3,
        2,
        2,
    )
    assert "submit" not in shard.steps()
    # A deletion in the call gives its document back, as main counts the call's delta.
    both = [_gone("doc://a"), _row("doc://b")]
    refused_rows = await content_documents.insert_many(
        both, admission=_admitted(both[1]), over={"doc://a": 5}, texts=_texts("doc://b")
    )
    assert refused_rows == {}
    assert [e.source_uri for e in shard.sent()] == ["doc://a", "doc://b"]


def _in_bucket(bucket: int, n: int, buckets: int = 2) -> list[str]:
    """`n` addresses in writer bucket `bucket` of `buckets`."""
    found = []
    i = 0
    while len(found) < n:
        uri = f"doc://{bucket}-{i}"
        if content_directory.doc_bucket(doc_address(uri), buckets) == bucket:
            found.append(uri)
        i += 1
    return found


@pytest.mark.parametrize(
    ("deleted", "added", "retiring"),
    [
        ((0,), (1,), [1]),
        ((0,), (0,), [0]),
        ((0, 0), (1, 1), [1, 1]),
        ((0, 1), (1, 1), [1, 0]),
    ],
)
async def test_an_addition_a_deletion_in_another_bucket_makes_room_for_carries_it_as_retiring(
    shard: Shard,
    monkeypatch: pytest.MonkeyPatch,
    deleted: tuple[int, ...],
    added: tuple[int, ...],
    retiring: list[int],
) -> None:
    """At the org's documents limit, a call that deletes as many documents as it adds, by
    writer bucket. Fails when an addition a deletion in another bucket makes room for is not
    marked, as that bucket's writer would refuse it alone, or when one beside its bucket's
    own deletion is, as the writer counts that one itself."""

    async def entry(_org: str, _namespace: str) -> Directory:
        return replace(DIRECTORY, writer_buckets=2)

    monkeypatch.setattr(content_documents, "entry_of", entry)
    content_quotas.seed("acme", cm.Usage(documents=3))
    addresses = {b: iter(_in_bucket(b, 4)) for b in (0, 1)}
    gone = [next(addresses[b]) for b in deleted]
    new = [next(addresses[b]) for b in added]
    shard.heads = {u: _head(u) for u in gone}
    rows = [*(_gone(u) for u in gone), *(_row(u) for u in new)]
    refused = await content_documents.insert_many(
        rows,
        admission=_admitted(*(_row(u) for u in new)),
        over=dict.fromkeys(gone, 5),
        texts=_texts(*new),
    )
    assert refused == {}
    assert [e.retiring for e in shard.sent() if e.op is Op.WRITE] == retiring
    assert all(e.retiring == 0 for e in shard.sent() if e.op is Op.DELETE)


async def test_originals_are_read_once_the_checks_passed_and_records_go_before_the_batch(
    shard: Shard,
) -> None:
    """Fails when a refused write reads its originals, or when a removal's governance records
    are left for the way out, after the batch."""
    read: list[str] = []

    async def originals_of(row: Any) -> list[bytes]:
        read.append(str(row["source_uri"]))
        return [b"file", b"artifact"]

    row = _row("doc://b")
    content_quotas.seed("acme", cm.Usage(documents=3))
    with pytest.raises(QuotaExceededError):
        await content_documents.insert_one(
            row,
            admission=_admitted(row),
            over=0,
            text=_texts("doc://b")["doc://b"],
            originals_of=originals_of,
        )
    assert read == []
    content_quotas.seed("acme", cm.Usage(documents=1))
    shard.done.clear()
    await content_documents.insert_one(
        row,
        admission=_admitted(row),
        over=0,
        text=_texts("doc://b")["doc://b"],
        originals_of=originals_of,
    )
    assert read == ["doc://b"]
    assert shard.steps() == ["heads", "erasure", "quotas", "record", "submit"]
    [written] = shard.sent()
    blobs = written.rows["document_blobs"]
    assert [r["sha256"] for r in blobs] == [
        hashlib.sha256(b"file").hexdigest(),
        hashlib.sha256(b"artifact").hexdigest(),
    ]


async def test_a_refusal_the_writer_meets_after_the_checks_comes_back_by_row(
    shard: Shard,
) -> None:
    """A head, a hold or a quota that changed after the checks' reads refuses its own row
    in the writer's batch, and the call's other rows are written; `insert_one` raises it."""
    shard.heads = {u: _head(u) for u in ("doc://a", "doc://b")}
    shard.refusals = {"doc://b": Refusal.HELD}
    refused = await content_documents.insert_many(
        [_gone("doc://a"), _gone("doc://b")],
        admission=NO_NEW_TEXT,
        over={"doc://a": 5, "doc://b": 5},
    )
    assert list(refused) == ["doc://b"] and isinstance(refused["doc://b"], LegalHoldError)
    assert [e.source_uri for e in shard.sent()] == ["doc://a", "doc://b"]
    with pytest.raises(LegalHoldError):
        await content_documents.insert_one(_gone("doc://b"), admission=NO_NEW_TEXT, over=5)
    assert await content_documents.insert_many([], admission=NO_NEW_TEXT, over={}) == {}


async def test_a_moved_head_refuses_the_call_before_the_batch(shard: Shard) -> None:
    shard.heads = {u: _head(u) for u in ("doc://a", "doc://b")}
    with pytest.raises(HeadMoved) as moved:
        await content_documents.insert_many(
            [_gone("doc://a"), _gone("doc://b")],
            admission=NO_NEW_TEXT,
            over={"doc://a": 5, "doc://b": 4},
        )
    assert moved.value.source_uri == "doc://b"
    assert "submit" not in shard.steps()


# -- a move's copy and its take-back, a restore and its undo, a move's originals, a sync state


# The passage a stored version hides, in a row's `hidden_json`.
PASSAGE = HiddenSpan(passage_sha256("plan"), min(REASONS), "", 4, 8)
HIDDEN = json.dumps([PASSAGE.to_dict()])


def _stored_segments() -> list[Segment]:
    """A version as its shard stores it: one chunk marked by its hidden passage, a noise
    label and its embedding context."""
    mark = ChunkMark(PASSAGE.reason, PASSAGE.passage_sha256, 1)
    text = Text([Chunk(idx=0, text="the plan", context="")], marks=[mark])
    [cut] = content_documents.text_segments({"content": "the plan", "hidden_json": HIDDEN}, text)
    return [replace(cut, context="kept context", noise=True)]


def test_a_stored_version_cut_again_with_its_own_marks_is_the_version_as_stored() -> None:
    """Fails when the copy's cut loses a chunk's hidden mark or its passage."""
    stored = _stored_segments()
    assert stored[0].hidden_passage != 0
    text = Text(segments=stored, marks=segments.marks(stored))
    found = content_documents.text_segments({"content": "the plan", "hidden_json": HIDDEN}, text)
    assert found == [replace(s, context="") for s in stored]
    assert text.contexts == ("kept context",)


@pytest.fixture
def _source(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, Any]]:
    """The source's version as its shard stores it, each read recorded."""
    read: list[tuple[str, str, Any]] = []

    async def versions_at(
        org: str, namespace: str, at: dict[str, tuple[int, bool]]
    ) -> dict[str, shard_segments.Version]:
        read.append((org, namespace, at))
        if namespace == "gone":
            return {}
        return {uri: shard_segments.Version(_stored_segments()) for uri in at}

    monkeypatch.setattr(shard_segments, "versions_at", versions_at)
    return read


async def test_a_moves_copy_is_checked_as_insert_one_and_cut_as_its_source_is_stored(
    shard: Shard, _source: list[tuple[str, str, Any]]
) -> None:
    """Fails on main, which has no shard write of a move's copy: the copy is cut as the
    source's version is stored, takes its originals and carried rows, and adds no document,
    as its op deletes the source next."""
    row = _row("doc://a", hidden_json=HIDDEN)
    carried = {"datasets": ({"dataset_id": "t"},)}
    await content_documents.copy(
        row,
        admission=_admitted(row),
        over=0,
        source="drafts",
        source_over=9,
        originals=[b"file"],
        carried=carried,
    )
    assert _source == [("acme", "drafts", {"doc://a": (9, False)})]
    assert shard.steps() == ["erasure", "heads", "submit"]
    [written] = shard.sent()
    assert (written.op, written.over, written.retiring) == (Op.WRITE, None, 1)
    assert list(written.segments) == [replace(s, context="") for s in _stored_segments()]
    assert written.contexts == ("kept context",)
    assert written.rows["datasets"] == ({"dataset_id": "t"},)
    blobs = written.rows["document_blobs"]
    assert [r["sha256"] for r in blobs] == [hashlib.sha256(b"file").hexdigest()]


async def test_a_copy_its_checks_refuse_or_of_a_version_gone_sends_nothing(
    shard: Shard, _source: list[tuple[str, str, Any]]
) -> None:
    row = _row("doc://a")
    with pytest.raises(BackendUnavailableError):
        await content_documents.copy(
            row, admission=_admitted(), over=0, source="drafts", source_over=9
        )
    assert shard.done == [] and _source == []
    with pytest.raises(DocumentErased):
        await content_documents.copy(
            row, admission=_admitted(row), over=0, source="gone", source_over=9
        )
    assert shard.steps() == ["erasure"]


def test_a_moves_copy_is_admitted_at_the_documents_limit_as_mains_is() -> None:
    """A write of a new document adds one; a move's copy, whose source its op deletes next,
    adds none, as main's `org_quota.retiring(1)` admits it."""
    copy = replace(_write("doc://a"), retiring=1)
    assert cm.entry_documents(_write("doc://a"), []) == 1
    assert cm.entry_documents(copy, []) == 0
    full = cm.Usage(documents=10)
    assert cm.past_quota(full, cm.Limits(documents=10), [(1, 0), (0, 0)]) == {
        0: Refusal.QUOTA_DOCUMENTS
    }


@pytest.mark.parametrize(
    ("refused", "erased"),
    [
        (HeadMoved("doc://a"), False),
        (LegalHoldError(PRESERVED["delete"]), False),
        (HoldsUnreadableError(unreadable_message("delete")), False),
        (DocumentErased(), True),
        (ErasureUnfinished("an erasure may reach it"), True),
        (ErasureRunningError("an erasure of this namespace is running"), True),
    ],
)
def test_each_refusal_of_a_moves_tombstone_takes_the_copy_back_and_an_erasure_erases_it(
    refused: Exception, erased: bool
) -> None:
    """Fails when a switched call site that catches main's `writes.STORE_REFUSALS` misses
    the shard's refusal of a namespace an erasure is dropping (ErasureRunningError)."""
    assert isinstance(refused, content_documents.MOVE_REFUSALS)
    assert isinstance(refused, content_documents.MOVE_ERASED) is erased


def _version(version: int, state: str, sha: str = "sha-a", head_version: int = 9) -> StoredHead:
    return StoredHead(
        doc_key=doc_address("doc://a"),
        content_version=version,
        head_version=head_version,
        state=state,
        revision=1,
        content_sha256=sha,
        erased_hashes=(),
        tags=(),
        row={"access_group": b"g" * 16},
    )


@pytest.fixture
def _versions(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The document's stored versions `found["heads"]`, as a restore, a take-back and an
    undo read them, and the entries each submits in `found["sent"]`."""
    found: dict[str, Any] = {"heads": [_version(5, "deleted")], "sent": [], "holds": []}
    group = namespace_group(11, DIRECT)

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def stored(_entry: Directory, uris: list[str]) -> dict[bytes, list[StoredHead]]:
        return {doc_address(u): found["heads"] for u in uris}

    async def versions_at(
        org: str, namespace: str, at: dict[str, tuple[int, bool]]
    ) -> dict[str, shard_segments.Version]:
        return {uri: shard_segments.Version(_stored_segments()) for uri in at}

    async def client(_shard: int) -> object:
        return object()

    async def stored_groups(*_args: Any) -> dict[bytes, Any]:
        return {b"g" * 16: group}

    async def submit(_entry: Directory, entries: list[Entry]) -> list[Refusal | None]:
        found["sent"].extend(entries)
        return [None] * len(entries)

    async def hold(org: str, namespace: str, *, what: str) -> None:
        found["holds"].append((org, namespace))

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_documents, "_stored", stored)
    monkeypatch.setattr(shard_segments, "versions_at", versions_at)
    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(group_store, "stored_groups", stored_groups)
    monkeypatch.setattr(content_writer, "submit", submit)
    monkeypatch.setattr(erasure_hold, "hold", hold)
    return found


async def test_a_take_back_takes_back_the_copy_while_it_is_the_head_or_erases_each_version(
    _versions: dict[str, Any],
) -> None:
    """The versions of the copy's revision and text past the one read: an older one, or
    one already erased, is left; another text is not the copy's."""
    copy = _doc("doc://a", revision=1)
    _versions["heads"] = [_version(4, "deleted"), _version(6, "erased"), _version(7, "live")]
    await content_documents.take_back(copy, 4, erased=False)
    [back] = _versions["sent"]
    assert (back.op, back.content_version, back.over) == (Op.TAKE_BACK, 7, Read(7, 9))
    _versions["sent"].clear()
    await content_documents.take_back(copy, 4, erased=True)
    [erased] = _versions["sent"]
    assert (erased.op, erased.content_version, erased.erasure) == (Op.ERASE, 7, True)
    # A later write of the address is its head: nothing is taken back.
    _versions["sent"].clear()
    _versions["heads"] = [_version(7, "superseded"), _version(8, "live", sha="sha-b")]
    await content_documents.take_back(copy, 4, erased=False)
    assert _versions["sent"] == []


async def test_a_restores_undo_under_an_erasure_erases_the_version_it_made_live(
    _versions: dict[str, Any],
) -> None:
    """Fails on main, which has no shard twin of `restore._drop_restored`: the restored
    version is erased at once, so the masking pass deletes its rows, and no other."""
    _versions["heads"] = [_version(3, "superseded"), _version(5, "live", head_version=12)]
    await content_documents.drop_restored("acme", "team", "doc://a", 5)
    [erased] = _versions["sent"]
    assert (erased.op, erased.content_version, erased.erasure) == (Op.ERASE, 5, True)
    _versions["sent"].clear()
    _versions["heads"] = [_version(5, "erased")]
    await content_documents.drop_restored("acme", "team", "doc://a", 5)
    assert _versions["sent"] == []


async def test_a_restores_write_back_makes_the_deleted_version_live_as_the_row_main_writes(
    _versions: dict[str, Any],
) -> None:
    """Fails on main, whose `restore` takes no row: the restored head takes the head columns
    and sealed metadata of the row main writes back."""
    row = _doc("doc://a", title="plan", blob_path="", description="kept")
    await content_documents.restore(row, admission=_admitted(row), over=5)
    [restored] = _versions["sent"]
    assert _versions["holds"] == [("acme", "team")]
    assert (restored.op, restored.content_version, restored.over) == (Op.RESTORE, 5, Read(5, 9))
    assert restored.head["title"] == "plan"
    assert (restored.sealed["blob_path"], restored.sealed["description"]) == ("", "kept")
    assert list(restored.segments) == _stored_segments()
    assert restored.contexts == ("kept context",)


@pytest.mark.parametrize(
    ("heads", "raised"),
    [
        ([_version(5, "live")], HeadMoved),
        ([_version(4, "deleted")], HeadMoved),
        ([_version(5, "erased")], DocumentErased),
        ([], HeadMoved),
    ],
)
async def test_a_restore_of_a_head_that_is_not_the_deleted_version_read_is_refused(
    _versions: dict[str, Any], heads: list[StoredHead], raised: type[Exception]
) -> None:
    _versions["heads"] = heads
    row = _doc("doc://a")
    with pytest.raises(raised):
        await content_documents.restore(row, admission=_admitted(row), over=5)
    assert _versions["sent"] == []


async def test_a_restore_the_suites_did_not_admit_reads_and_sends_nothing(
    _versions: dict[str, Any],
) -> None:
    with pytest.raises(BackendUnavailableError):
        await content_documents.restore(_doc("doc://c", "sha-c"), admission=_admitted(), over=5)
    assert _versions["sent"] == [] and _versions["holds"] == []


UPLOAD, ARTIFACT = hashlib.sha256(b"upload").hexdigest(), hashlib.sha256(b"artifact").hexdigest()


@pytest.mark.parametrize(
    ("row", "held", "read", "data", "cleared"),
    [
        (
            {"blob_path": UPLOAD, "artifact_sha256": ARTIFACT},
            {UPLOAD: b"upload", ARTIFACT: b"artifact"},
            [UPLOAD, ARTIFACT],
            (b"upload", b"artifact"),
            {},
        ),
        (
            {"blob_path": UPLOAD, "artifact_sha256": ARTIFACT},
            {ARTIFACT: b"artifact"},
            [UPLOAD, ARTIFACT],
            (b"artifact",),
            NO_ORIGINAL,
        ),
        (
            {"blob_path": UPLOAD, "artifact_sha256": ARTIFACT},
            {UPLOAD: b"upload"},
            [UPLOAD, ARTIFACT],
            (b"upload",),
            {"artifact_sha256": ""},
        ),
        # An erasure took the upload: bytes of its sha another upload keeps are not read.
        (
            {"blob_path": UPLOAD, "blob_erased_at": datetime(2026, 1, 2)},
            {},
            [],
            (),
            NO_ORIGINAL,
        ),
        ({}, {}, [], (), {}),
    ],
)
async def test_a_moves_originals_are_the_sources_and_each_it_lacks_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any],
    held: dict[str, bytes],
    read: list[str],
    data: tuple[bytes, ...],
    cleared: dict[str, Any],
) -> None:
    """Fails on main, which has no shard read of a move's originals: what
    `move._store_originals` copies and clears."""
    asked: list[list[str]] = []

    async def originals(org: str, namespace: str, shas: list[str]) -> dict[str, bytes]:
        asked.append(shas)
        return {s: held[s] for s in shas if s in held}

    monkeypatch.setattr(content_documents, "_originals", originals)
    found = await content_documents.source_originals(_doc("doc://a", **row))
    assert asked == [read]
    assert (found.data, dict(found.cleared)) == (data, cleared)


async def test_an_original_is_read_whole_from_the_namespaces_shards_and_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Parts on two shards join; an original a part of which is missing is left out."""
    monkeypatch.setattr(content_documents, "ORIGINAL_PART_BYTES", 4)
    _, sealing = content_seal.subkeys(SourceKey(b"\x07" * 32))
    whole, cut = b"0123456789", b"abcdefgh"
    parts = [
        shard_originals.Part(r["sha256"], r["part"], r["size"], r["data"])
        for data in (whole, cut)
        for r in content_documents.original_rows(data, sealing, 7, 11, {})
    ]
    cut_sha = hashlib.sha256(cut).hexdigest()
    on_shard = {1: parts[:2], 2: [parts[2]]}  # the cut one's second part is on no shard
    two_shards = replace(DIRECTORY, shards=(ShardRange(0, 0, 1), ShardRange(1, 1, 2)))

    async def entry(_org: str, _namespace: str) -> Directory:
        return two_shards

    async def sealing_key(_entry: Directory) -> content_seal.SealingKey:
        return sealing

    async def client(shard: int) -> int:
        return shard

    async def read(
        shard: int, org_id: int, ns_id: int, shas: list[str]
    ) -> list[shard_originals.Part]:
        assert (org_id, ns_id) == (7, 11)
        return [p for p in on_shard[shard] if p.sha256 in shas]

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_documents, "_sealing_key", sealing_key)
    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(shard_originals, "parts", read)
    whole_sha = hashlib.sha256(whole).hexdigest()
    found = await content_documents._originals("acme", "team", [whole_sha, cut_sha])
    assert found == {whole_sha: whole}


async def test_a_sync_state_sends_what_changed_and_what_is_gone_then_its_head_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on main, which has no shard write of `pg_cursors.put`: an unchanged member is
    not sent again, a member the row no longer holds is sent empty, and the head follows the
    batch with no members."""
    source = str(uuid.uuid4())
    done: list[tuple[str, Any]] = []

    async def held_members(
        consumer: str, org: str, namespace: str, scope: str, source_id: str
    ) -> dict[tuple[str, str], str]:
        done.append(("read", (consumer, org, namespace, scope, source_id)))
        return {("files", "a"): "kept", ("files", "b"): "old", ("pages", "c"): "gone"}

    async def sync_turn(org: str, namespace: str, sync: tuple[dict[str, Any], ...]) -> None:
        done.append(("turn", {(r["map"], r["entry"]): r["member"] for r in sync}))

    async def put(org: str, consumer: str, namespace: str, scope: str, row: Row) -> None:
        done.append(("head", row))

    monkeypatch.setattr(shard_sync, "held_members", held_members)
    monkeypatch.setattr(content_documents, "sync_turn", sync_turn)
    monkeypatch.setattr(shard_sync, "put", put)
    members = {"files": {"a": "kept", "b": "new", "d": "added"}}
    row = Row(source_id=source, value="v", detail="{}", members=members)
    await content_documents.put_sync("acme", "sync", "team", "drive", row)
    assert done == [
        ("read", ("sync", "acme", "team", "drive", source)),
        ("turn", {("files", "b"): "new", ("files", "d"): "added", ("pages", "c"): ""}),
        ("head", Row(source_id=source, value="v", detail="{}")),
    ]


async def test_a_carry_of_several_versions_is_one_batch_a_carry_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on main, which has no `carry_many`: each (source, version) is a carry of its
    own in one batch, and a refused one answers by its document."""
    sent: list[list[Entry]] = []

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def submit(_entry: Directory, entries: list[Entry]) -> list[Refusal | None]:
        sent.append(entries)
        return [None, Refusal.ERASED]

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_writer, "submit", submit)
    rows = {
        ("doc://a", 5): {"document_parses": [{"version": 1}]},
        ("doc://b", 6): {"document_anchors": [{"version": 2}], "document_parses": []},
    }
    refused = await content_documents.carry_many("acme", "team", rows)
    [entries] = sent
    assert [(e.source_uri, e.op, e.content_version) for e in entries] == [
        ("doc://a", Op.CARRY, 5),
        ("doc://b", Op.CARRY, 6),
    ]
    assert entries[1].rows == {"document_anchors": ({"version": 2},), "document_parses": ()}
    assert list(refused) == ["doc://b"] and isinstance(refused["doc://b"], DocumentErased)
    assert await content_documents.carry_many("acme", "team", {}) == {}


async def test_a_row_goes_onto_the_version_it_names_or_a_live_one_and_never_an_ended_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that names a version goes onto it, and is refused as the writer refuses a
    carry when the shard does not hold it or it ended; one that names none goes onto the
    newest version at its revision, or the newest, that did not end. Fails where a row
    naming a version not written yet goes onto another one, or where an ended version
    at the row's revision refuses a row a live version there takes."""

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def stored(_entry: Directory, uris: list[str]) -> dict[bytes, list[StoredHead]]:
        heads = [
            replace(
                _version(version, state),
                row={"agent": "-", "user_id": f"u{version}", "session_id": "-"},
            )
            for state, version in (
                ("superseded", 3),
                ("live", 5),
                ("withdrawn", 6),
                ("taken_back", 7),
                ("erased", 8),
            )
        ]
        return {content_seal.doc_address("doc://a"): heads}

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_documents, "_stored", stored)
    found = await content_documents.versions("acme", "team", ["doc://a", "doc://none"])
    assert [found.place("doc://a", {"doc_version": v}) for v in (3, 5)] == [3, 5]
    for version in (6, 7, 9):
        with pytest.raises(HeadMoved):
            found.place("doc://a", {"doc_version": version})
    with pytest.raises(DocumentErased):
        found.place("doc://a", {"doc_version": 8})
    # Every version is at revision 1, the newest of them erased.
    assert found.place("doc://a", {"revision": 1}) == 5
    assert found.place("doc://a", {"revision": 2}) == 5
    with pytest.raises(HeadMoved):
        found.place("doc://none", {"revision": 1})
    assert found.writers["doc://a", 5] == {"agent": "-", "user_id": "u5", "session_id": "-"}


async def test_stored_rows_open_under_their_versions_key_and_leave_out_a_keyless_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on main, which has no `stored_rows`: a row opens under the document key its
    version's head wraps, less the columns the writer fills in; a row of a version whose
    head holds no key is left out, and so is one of a withdrawn version, whose head keeps
    the key of the head it copies."""
    source = SourceKey(b"\x07" * 32)
    wrap_key, _ = content_seal.subkeys(source)
    document = content_seal.new_document_key()
    doc_key = content_seal.doc_address("doc://a")
    keyed, keyless = _version(5, "live"), _version(4, "erased")
    wrapped = content_seal.wrap(wrap_key, document)
    keyed = replace(
        keyed, row={**keyed.row, "wrapped_key": wrapped, "key_no": 0, "source_id": DIRECT}
    )
    keyless = replace(
        keyless, row={**keyless.row, "wrapped_key": b"", "key_no": 0, "source_id": DIRECT}
    )
    withdrawn = replace(_version(6, cb.WITHDRAWN), row=keyed.row)
    plain = {
        "org_id": 7,
        "ns_id": 11,
        "org": "acme",
        "namespace": "team",
        "doc_key": doc_key,
        "source_uri": "doc://a",
        "ins_time": datetime(2026, 1, 1),
        "version": 3,
    }
    live = cb.seal_carried(
        "document_parses",
        {**plain, "content_version": 5, "sections_enc": ["Intro"]},
        document,
        7,
        11,
    )
    erased = {**plain, "content_version": 4, "sections_enc": "sealed under a gone key"}

    async def entry(_org: str, _namespace: str) -> Directory:
        return DIRECTORY

    async def stored(_entry: Directory, uris: list[str]) -> dict[bytes, list[StoredHead]]:
        return {doc_key: [keyed, keyless, withdrawn]}

    class _Conn:
        async def __aenter__(self) -> object:
            return object()

        async def __aexit__(self, *_: Any) -> None:
            return None

    async def read_keys(_conn: object, org: str, refs: Any) -> dict[Any, SourceKey]:
        return {ref: source for ref in refs}

    async def client(_shard: int) -> object:
        return object()

    async def document_rows(_c: object, table: str, *_args: Any) -> list[dict[str, Any]]:
        assert table == "document_parses"
        return [live, erased, {**live, "content_version": 6}]

    monkeypatch.setattr(content_documents, "entry_of", entry)
    monkeypatch.setattr(content_documents, "_stored", stored)
    monkeypatch.setattr(content_documents.pg, "connection", _Conn)
    monkeypatch.setattr(source_keys, "read_keys", read_keys)
    monkeypatch.setattr(content_directory, "writer_client", client)
    monkeypatch.setattr(shard_carried, "document_rows", document_rows)
    [row] = await content_documents.stored_rows("acme", "team", "document_parses", ["doc://a"])
    assert row == content_documents.Stored(
        "doc://a", 5, {"source_uri": "doc://a", "version": 3, "sections_enc": ["Intro"]}
    )

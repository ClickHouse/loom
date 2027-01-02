"""`content_documents`' pure parts: a row's text as segments, an original's sealed parts,
the error each refusal answers and the refused rows a batch answers, and the commits it
refuses before any read."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.core.errors import (
    HoldsUnreadableError,
    LegalHoldError,
    QuotaExceededError,
    RateLimitedError,
)
from server.knowledge.app import content_documents, content_quotas, content_writer
from server.knowledge.app.content_documents import Text
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal
from server.knowledge.domain.content_seal import DIRECT, SourceKey
from server.knowledge.domain.extract.artifact import Locator
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import REASONS, HiddenSpan, passage_sha256
from server.knowledge.domain.legal_holds import PRESERVED, unreadable_message
from server.knowledge.domain.segments import Segment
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

    monkeypatch.setattr(content_documents, "_entry", entry)
    monkeypatch.setattr(content_writer, "submit", submit)
    turn = ({"source_id": "s-1", "map": "files", "entry": "f", "member": "doc://a"},)
    await content_documents.sync_turn("acme", "team", turn)
    [alone] = sent
    assert (alone.op, alone.sync, alone.source_uri) == (Op.SYNC, turn, "sync:s-1")
    await content_documents.sync_turn("acme", "team", ())
    assert len(sent) == 1

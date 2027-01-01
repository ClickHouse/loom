"""`content_documents`' pure parts: a row's text as segments, an original's sealed parts,
the refusal each batch answer raises, and the commits it refuses before any read."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.core.errors import HoldsUnreadableError, LegalHoldError, QuotaExceededError
from server.knowledge.app import content_documents, content_quotas
from server.knowledge.app.content_documents import Text
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal
from server.knowledge.domain.content_seal import DIRECT, SourceKey
from server.knowledge.domain.hidden_text import REASONS, HiddenSpan, passage_sha256
from server.knowledge.domain.legal_holds import unreadable_message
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


def test_held_documents_answer_423_naming_each_of_them() -> None:
    entries = [_delete("doc://a"), _write("doc://b"), _delete("doc://c")]
    with pytest.raises(LegalHoldError) as held:
        content_documents._raise_refused(
            DIRECTORY, entries, [Refusal.HELD, Refusal.HOLDS_UNREADABLE, Refusal.HELD]
        )
    assert held.value.status_code == 423
    assert held.value.extra == {
        "namespace": "team",
        "source_uri": "doc://a",
        "held": ["doc://a", "doc://c"],
        "held_count": 2,
    }


@pytest.mark.parametrize(
    ("entry", "verb"), [(_delete("doc://a"), "delete"), (_write("doc://a"), "retag")]
)
def test_unread_holds_answer_503_worded_by_what_the_entry_would_do(entry: Entry, verb: str) -> None:
    with pytest.raises(HoldsUnreadableError) as unread:
        content_documents._raise_refused(DIRECTORY, [entry], [Refusal.HOLDS_UNREADABLE])
    assert unread.value.message == unreadable_message(verb)


@pytest.mark.parametrize(
    ("refusal", "raised"),
    [
        (Refusal.ERASED, DocumentErased),
        (Refusal.MOVED, HeadMoved),
        (Refusal.CONFLICT, HeadMoved),
        (Refusal.ABSENT, HeadMoved),
    ],
)
def test_the_first_other_refusal_raises_as_the_postgres_commit_does(
    refusal: Refusal, raised: type[Exception]
) -> None:
    entries = [_write("doc://a"), _write("doc://b")]
    with pytest.raises(raised):
        content_documents._raise_refused(DIRECTORY, entries, [None, refusal])
    content_documents._raise_refused(DIRECTORY, entries, [None, None])


@pytest.fixture
def _quotas() -> Iterator[None]:
    """The org's usage as this process read it, none before and after."""
    content_quotas._orgs.clear()
    yield
    content_quotas._orgs.clear()


@pytest.mark.usefixtures("_quotas")
@pytest.mark.parametrize(
    ("refusal", "unit", "limit", "usage", "adding"),
    [
        (Refusal.QUOTA_DOCUMENTS, "documents", 3, 3, 1),
        (Refusal.QUOTA_STORED_BYTES, "stored_bytes", 100, 96, 8),
        (Refusal.QUOTA_WRITTEN_BYTES, "written_bytes_per_hour", 50, 45, 8),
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
    monkeypatch.setattr(
        content_quotas,
        "limits",
        lambda _org: cm.Limits(documents=3, stored_bytes=100, written_bytes_per_hour=50),
    )
    content_quotas.seed("acme", cm.Usage(documents=3, stored_bytes=96, written_bytes=45))
    with pytest.raises(QuotaExceededError) as refused:
        content_documents._raise_refused(DIRECTORY, [_write("doc://a")], [refusal])
    assert refused.value.status_code == 409
    found: dict[str, Any] = refused.value.extra
    assert (found["unit"], found["limit"], found["usage"], found["adding"]) == (
        unit,
        limit,
        usage,
        adding,
    )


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
    ],
)
async def test_a_commit_of_two_namespaces_a_source_twice_or_rows_with_no_text_is_refused(
    rows: list[dict[str, Any]], extra: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        await content_documents.commit(rows, over={}, **extra)

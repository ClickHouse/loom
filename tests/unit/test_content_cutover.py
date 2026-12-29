"""The content tier's cutover copy of one document, pure
(server/knowledge/domain/content_cutover.py): each version's state, its segments cut from
its text or rebuilt from its chunks with its hidden passages kept, its vector of record cut
from the provider's vector, its head's plain columns and sealed metadata, and the verify's
checksum."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone

import pytest

from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import segments
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan, passage_sha256

AT = datetime(2026, 3, 4, 5, 6, 7)


def _chunks(text: str, *, starts: bool = True) -> list[cc.OldChunk]:
    out, at = [], 0
    for i, line in enumerate(text.splitlines(keepends=True)):
        out.append(cc.OldChunk(i, line, start=at if starts else None))
        at += len(line)
    return out


def test_the_head_version_is_live_or_deleted_and_every_earlier_one_superseded() -> None:
    assert cc.states([1, 5, 9, 12], 9, deleted=False) == {
        1: "superseded",
        5: "superseded",
        9: "live",
    }
    assert cc.states([5, 9], 9, deleted=True) == {5: "superseded", 9: "deleted"}
    # A head with no chunk rows of its own version still has its head.
    assert cc.states([], 3, deleted=False) == {3: "live"}


def test_segments_are_cut_from_the_text_by_the_chunks_windows() -> None:
    text = "alpha line\nbeta line\ngamma\n"
    found = cc.version_segments(_chunks(text), text)
    assert segments.join(found) == text
    assert [(s.window_start, s.window_end) for s in found] == [(0, 11), (11, 21), (21, 27)]
    # Chunks with no stored start are found in the text in order.
    assert segments.join(cc.version_segments(_chunks(text, starts=False), text)) == text


def test_a_version_without_its_text_is_rebuilt_from_its_chunks() -> None:
    text = "one\ntwo\nthree\n"
    assert segments.join(cc.version_segments(_chunks(text))) == text
    # Chunks the text does not hold rebuild the version from the chunks too.
    assert segments.join(cc.version_segments(_chunks(text), "other text")) == text
    # Overlapping windows at their starts; a gap before a chunk reads as spaces.
    overlapping = [cc.OldChunk(0, "abcdef", start=0), cc.OldChunk(1, "defgh", start=3)]
    assert cc.rebuilt(overlapping) == ("abcdefgh", [0, 3])
    assert cc.rebuilt([cc.OldChunk(0, "ab", start=0), cc.OldChunk(1, "cd", start=4)]) == (
        "ab  cd",
        [0, 4],
    )
    # Blocks with no start are joined a line apart, as main joins a file's blocks.
    blocks = [cc.OldChunk(0, "first block"), cc.OldChunk(1, "second block")]
    assert cc.rebuilt(blocks) == ("first block\nsecond block", [0, 12])


def test_a_hidden_passage_stays_hidden() -> None:
    secret = "the code is 1234"
    text = f"intro\n{secret}\noutro\n"
    mark = ChunkMark("secret", passage_sha256(secret), 1)
    chunks = _chunks(text)
    chunks[1] = cc.OldChunk(1, chunks[1].text, start=chunks[1].start, mark=mark)
    start = text.index(secret)
    span = HiddenSpan(passage_sha256(secret), "secret", "", start, start + len(secret))
    with_text = cc.version_segments(chunks, text, [span])
    assert [s.hidden for s in with_text] == [0, 1, 0]
    assert with_text[1].spans == (span,)
    # Rebuilt, the hidden chunk's passage covers its whole window.
    rebuilt = cc.version_segments(chunks)
    [kept] = rebuilt[1].spans
    assert (kept.passage_sha256, kept.start, kept.end) == (mark.passage, 6, 23)
    # Two hidden chunks in a row keep their passages apart.
    both = [
        cc.OldChunk(0, "abcdef", start=0, mark=ChunkMark("secret", passage_sha256("p0"), 1)),
        cc.OldChunk(1, "defgh", start=3, mark=ChunkMark("secret", passage_sha256("p1"), 1)),
    ]
    spans = [(h.start, h.end) for s in cc.version_segments(both) for h in s.spans]
    assert spans == [(0, 3), (3, 8)]


def test_the_vector_of_record_is_the_renormalised_prefix_as_int8() -> None:
    assert cc.vector_of_record((), 4) is None
    vector = cc.vector_of_record([3.0, 4.0, 100.0], 2)
    assert vector is not None
    assert vector.values.tolist() == [95, 127]
    assert math.isclose(vector.scale, 0.8 / 127, rel_tol=1e-6)
    with pytest.raises(ValueError):
        cc.vector_of_record([1.0], 2)


def test_the_head_row_splits_into_plain_columns_and_sealed_metadata() -> None:
    passage = passage_sha256("seen")
    row = {
        "title": "T",
        "tags": ["a", "b"],
        "user_id": "ana",
        "retention_days": 7,
        "hidden_visible": [passage],
        "protected_at": datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=2))),
        "hidden_checked": True,
        "access_json": "{}",
        "content": "the text",
        "metadata": '{"k": 1}',
        "superseded_at": AT,
        "format": "md",
    }
    plain = cc.head_columns(row)
    assert plain == {
        "title": "T",
        "tags": ["a", "b"],
        "user_id": "ana",
        "retention_days": 7,
        "hidden_visible": [segments.passage_id(passage)],
        "protected_at": datetime(2026, 1, 1, 10),
        "hidden_checked": 1,
    }
    assert cc.sealed_fields(row) == {
        "metadata": '{"k": 1}',
        "superseded_at": AT.isoformat(),
        "format": "md",
    }
    assert cc.head_columns({"protected_at": "2026-01-01T10:00:00+00:00"}) == {
        "protected_at": datetime(2026, 1, 1, 10)
    }


def test_the_checksum_sums_each_rows_digest() -> None:
    row = (b"k" * 16, 7, "live", "sha")
    digest = hashlib.sha256(b"k" * 16 + b"\x1f7\x1flive\x1fsha").digest()
    one = int.from_bytes(digest[:8], "little")
    assert cc.checksum([row]) == one
    assert cc.checksum([row, row]) == (2 * one) % 2**64
    assert cc.checksum([]) == 0

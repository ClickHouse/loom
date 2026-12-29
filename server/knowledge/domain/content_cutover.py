"""The content tier's cutover copy of one document, pure
(docs/architecture/content-shards.md#the-cutover-copy): the state of each version main
keeps, its segments from its chunks, its vectors of record from the provider's vectors, its
head's plain columns and the checksum the verify compares.

Main keeps the newest version's text whole and every retained version's chunks, each chunk
with its embedding. A version's segments are cut from its text by its chunks' windows, as
a write cuts them, so its chunk boundaries and with them its vectors stay valid. A version
whose text main no longer holds, or whose chunks do not lie in it, is rebuilt from its
chunks: each one placed where it starts, or on a line of its own past the text before it
where it holds no start. A hidden chunk of a rebuilt version keeps its passage, which then
covers its whole window, so the copy never shows more than main showed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from server.core.vectors.prefix import project
from server.knowledge.domain import segments as seg
from server.knowledge.domain.content_vectors import Int8Vector, int8_of
from server.knowledge.domain.document_heads import TEXT_KEYS
from server.knowledge.domain.hidden_text import ChunkMark, HiddenSpan
from server.knowledge.domain.section_split import blank_markers, marker_lines
from server.knowledge.domain.segments import ChunkWindow, Segment

# The head columns main's head row carries as they are, beside the identity the copy sets.
_CARRIED: Final = (
    "agent",
    "user_id",
    "session_id",
    "source_link",
    "title",
    "actor",
    "source_class",
    "author_kind",
    "published_by",
    "protected_by",
    "protected_channel",
    "hidden_visible_by",
    "derived_from_run",
)
_COUNTS: Final = ("retention_days", "org_retention_days", "warm_days", "label_set_id")
_LISTS: Final = ("tags", "input_namespaces", "reach_removed")
_TIMES: Final = ("hidden_visible_at", "protected_at")
_PASSAGES: Final = ("hidden_visible", "hidden_reviewed")
# The keys of main's head row the copy writes to plain columns or leaves to the shard's own
# columns; the rest is the version's sealed metadata (`enc`).
_PLAIN: Final = frozenset(
    {
        *_CARRIED,
        *_COUNTS,
        *_LISTS,
        *_TIMES,
        *_PASSAGES,
        *TEXT_KEYS,
        "org",
        "namespace",
        "source_uri",
        "version",
        "revision",
        "deleted",
        "content_sha256",
        "hidden_checked",
        "access_json",
    }
)


@dataclass(frozen=True)
class OldChunk:
    """One chunk row main keeps of a version: its index, text and context, where its
    window starts in the version's text (None when the row holds no start), its heading
    path and speakers, its hidden mark and its embedding (empty when not embedded)."""

    chunk: int
    text: str
    context: str = ""
    start: int | None = None
    path: tuple[str, ...] = ()
    speakers: tuple[str, ...] = ()
    mark: ChunkMark = ChunkMark()
    embedding: Sequence[float] = ()


@dataclass(frozen=True)
class OldVersion:
    """A version main keeps: its number, when it was written, its revision, its chunks in
    chunk order and the head columns its chunk rows name (its writer and its class)."""

    version: int
    at: datetime
    revision: int
    chunks: tuple[OldChunk, ...]
    columns: Mapping[str, str] = field(default_factory=dict)


def states(versions: Iterable[int], newest: int, *, deleted: bool) -> dict[int, str]:
    """The head state of each version main keeps at or below its head's version `newest`:
    the head's own version live, or deleted for a deleted document, and every earlier one
    superseded. A version past the head's was never committed and is left out."""
    out = {v: "superseded" for v in versions if v < newest}
    out[newest] = "deleted" if deleted else "live"
    return out


def _starts(text: str, chunks: Sequence[OldChunk]) -> list[int] | None:
    """Where each chunk's window starts in `text`: its stored start when every chunk's text
    is the text at its start, the marker lines blanked as the text chunker blanks them,
    else each found from just past where the one before starts. None when a chunk is not
    in the text."""
    blanked = blank_markers(text)
    if all(
        c.start is not None and blanked[c.start : c.start + len(c.text)] == c.text for c in chunks
    ):
        return [int(c.start or 0) for c in chunks]
    found, after = [], 0
    for c in chunks:
        at = text.find(c.text, after)
        if at < 0:
            return None
        found.append(at)
        after = at + 1
    return found


def rebuilt(chunks: Sequence[OldChunk]) -> tuple[str, list[int]]:
    """A version's text rebuilt from its chunks, with where each one's window starts: a
    chunk with a stored start at or past the one before it at that start, a gap before it
    as spaces, and one without on a line of its own after the text before it, as main joins
    an extracted file's blocks."""
    text, starts = "", list[int]()
    for c in chunks:
        if c.start is not None and (not starts or c.start >= starts[-1]):
            at = c.start
            text = text[:at].ljust(at) + c.text + text[at + len(c.text) :]
        else:
            at = len(text) + 1 if text else 0
            text = f"{text}\n{c.text}" if text else c.text
        starts.append(at)
    return text, starts


def _windows(chunks: Sequence[OldChunk], starts: Sequence[int], text: str) -> list[ChunkWindow]:
    return [
        ChunkWindow(at, min(at + len(c.text), len(text)), c.path, c.speakers, c.mark)
        for c, at in zip(chunks, starts, strict=True)
    ]


def _chunk_spans(chunks: Sequence[OldChunk], starts: Sequence[int], text: str) -> list[HiddenSpan]:
    """The hidden passage of each hidden chunk of a rebuilt version, over its whole window
    up to the next hidden chunk's, so the spans lie in order and apart."""
    hidden = [(at, c) for c, at in zip(chunks, starts, strict=True) if c.mark.passage]
    spans = []
    for i, (at, c) in enumerate(hidden):
        end = min(at + len(c.text), len(text))
        if i + 1 < len(hidden):
            end = min(end, hidden[i + 1][0])
        spans.append(HiddenSpan(c.mark.passage, c.mark.reason, "", at, max(end, at)))
    return spans


def version_segments(
    chunks: Sequence[OldChunk], text: str | None = None, hidden: Sequence[HiddenSpan] = ()
) -> list[Segment]:
    """A version's segments: cut from its text `text` with its hidden passages `hidden`
    when main holds it and its chunks lie in it, else from its chunks' rebuilt text."""
    if text is not None and (starts := _starts(text, chunks)) is not None:
        blanks = [(o, o + len(line)) for o, line in marker_lines(text)]
        try:
            return seg.split(text, _windows(chunks, starts, text), blanks, hidden)
        except ValueError:
            pass
    whole, starts = rebuilt(chunks)
    spans = _chunk_spans(chunks, starts, whole)
    return seg.split(whole, _windows(chunks, starts, whole), (), spans)


def vector_of_record(embedding: Sequence[float], dims: int) -> Int8Vector | None:
    """A chunk's vector of record: the first `dims` coordinates of its provider vector,
    renormalised, as int8. None for a chunk main has not embedded."""
    if not embedding:
        return None
    return int8_of(project(list(embedding), dims))


def _time(value: Any) -> datetime | None:
    """A stored time as a naive UTC datetime, None for none."""
    if value in (None, ""):
        return None
    at = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def head_columns(row: Mapping[str, Any]) -> dict[str, Any]:
    """The plain head columns of main's head row `row`, typed as the shard's columns."""
    out: dict[str, Any] = {c: str(row[c]) for c in _CARRIED if row.get(c) is not None}
    out |= {c: int(row[c] or 0) for c in _COUNTS if c in row}
    out |= {c: [str(v) for v in row[c] or ()] for c in _LISTS if c in row}
    out |= {c: _time(row[c]) for c in _TIMES if c in row}
    out |= {
        c: [seg.passage_id(str(p)) for p in row[c] or ()]
        for c in _PASSAGES
        if isinstance(row.get(c), list)
    }
    if "hidden_checked" in row:
        out["hidden_checked"] = int(bool(row["hidden_checked"]))
    return out


def sealed_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """What of main's head row `row` no plain column holds: the version's metadata, which
    the copy seals into the head's `enc`, a time as its ISO text."""
    return {
        k: v.isoformat() if isinstance(v, datetime) else v
        for k, v in row.items()
        if k not in _PLAIN
    }


def checksum(rows: Iterable[tuple[bytes, int, str, str]]) -> int:
    """The verify's checksum of head rows, each (doc_key, content_version, state,
    content_sha256): the sum, modulo 2^64, of the first 8 bytes of each one's SHA-256 read
    little-endian, as `content_cutover.HEAD_SUMS` computes it on a shard."""
    total = 0
    for doc_key, version, state, sha in rows:
        digest = hashlib.sha256(doc_key + f"\x1f{version}\x1f{state}\x1f{sha}".encode()).digest()
        total += int.from_bytes(digest[:8], "little")
    return total % 2**64

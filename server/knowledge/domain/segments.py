"""A content namespace's document text as its shard stores it: one segment per chunk
(docs/architecture/content-shards.md#segments). Pure: no I/O.

The chunkers cut the windows as they do for every document. A chunk's segment is its
window's new text, and the segments tile the document's text from offset 0 with no gap and
no overlap: segment 0 runs from 0 to window 1's start, segment i from window i's start to
window i + 1's start, the last to the end. So the text is their join (`join`), and text no
window holds (a heading line, since a section's windows start at its body, or a preamble) is
in the segment before it, or in segment 0. Window i is rebuilt from segment i and the
segments after it up to window i's end (`window_text`), and embedded with its chunker's
context (`window`): the same characters the write embeds, so the input's digest is the same.

A segment's row (`seal`) holds its text sealed under its version's document key with its
heading path, level and index, its section's noise label, its speakers, the hidden passages
that start in it and its chunk's embedding context, so any one segment's text opens alone
and a read of a whole version cuts each passage by its exact span, and plain: its window's
start and end, so a read picks the segments a window reaches into without opening any, where
its text ends, so a read sizes its version's text by the last one, its version's chunk
count, so a read knows whether its shard holds them all (`whole`), and its chunk's
hidden-text mark. The sealed payload also holds the chunk's exact lookup keys, so a restore
and a recheck can index them again. The embedding drain rebuilds a chunk's embedding input
from the segments its window reaches (`reach`, `stored_input`): the window text and the
context the write embedded, without the window spec the write's context came from.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from server.knowledge.domain import content_seal
from server.knowledge.domain.chunking import Chunk, WindowContext, embedding_text
from server.knowledge.domain.content_seal import DocumentKey
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import HELD, VISIBLE, ChunkMark, HiddenSpan
from server.knowledge.domain.section_split import marker_lines

# A span of the document's text, `end` exclusive.
Span = tuple[int, int]


@dataclass(frozen=True, slots=True)
class ChunkWindow:
    """One chunk's window as its chunker cut it: its span of the document's text, its
    heading path, the speakers of its turns, its hidden-text mark, its heading's level and
    index (`Chunk.section_depth` and `section_idx`), whether its section is noise and its
    exact lookup keys (`Chunk.keys`, or an extracted block's `StructuralChunk.keys`)."""

    start: int
    end: int
    path: tuple[str, ...] = ()
    speakers: tuple[str, ...] = ()
    mark: ChunkMark = VISIBLE
    depth: int = 0
    section_idx: int = 0
    noise: bool = False
    keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Segment:
    """One chunk's segment: its text, which starts at its window's start (at 0 for chunk 0),
    where its window ends, how many chunks its version has, the window's heading path and
    speakers, the marker lines of its text that the window reads as spaces, the document's
    hidden passages that start in it (offsets into the document's text), its chunk's
    hidden-text mark, the passage as its 64-bit id (`passage_id`), and the window's heading
    level and index, noise label and exact lookup keys (`ChunkWindow`)."""

    chunk: int
    chunk_count: int
    window_start: int
    window_end: int
    text: str
    path: tuple[str, ...] = ()
    speakers: tuple[str, ...] = ()
    blanks: tuple[Span, ...] = ()
    hidden: int = 0
    hidden_reason: str = ""
    hidden_passage: int = 0
    spans: tuple[HiddenSpan, ...] = ()
    # The chunk's embedding context as an opened row holds it (`stored_input`). A write
    # carries its contexts apart (`seal`).
    context: str = ""
    depth: int = 0
    section_idx: int = 0
    noise: bool = False
    keys: tuple[str, ...] = ()

    @property
    def start(self) -> int:
        """Where the segment starts in the document's text."""
        return 0 if self.chunk == 0 else self.window_start

    @property
    def end(self) -> int:
        """Where the segment ends in the document's text, exclusive."""
        return self.start + len(self.text)


def passage_id(passage_sha256: str) -> int:
    """A hidden passage's id on a shard: the first 8 bytes of its SHA-256 (hex), big-endian;
    0 for none."""
    return int(passage_sha256[:16], 16) if passage_sha256 else 0


def split(
    text: str,
    windows: Sequence[ChunkWindow],
    blanks: Iterable[Span] = (),
    hidden: Sequence[HiddenSpan] = (),
) -> list[Segment]:
    """The segments of `text` cut by its chunks' `windows`, in chunk order. `blanks`: the
    spans of `text` the windows read as spaces (the marker lines the text chunker blanks).
    `hidden`: the text's hidden passages, in order and apart (`hidden_text.merged`), each
    kept by the segment it starts in. A chunk that holds a held value's placeholder keeps no
    keys, as main's chunk row keeps none. ValueError for no window, a window outside the text
    or starting before the one before it, or a chunk marked with a passage `hidden` lacks."""
    if not windows:
        raise ValueError("a document has at least one chunk")
    if any(not 0 <= w.start <= w.end <= len(text) for w in windows) or any(
        b.start < a.start for a, b in pairwise(windows)
    ):
        raise ValueError("each window lies in the text and starts at or past the one before")
    # A read cuts by the spans alone, so a chunk's mark without its span would serve it.
    if not {w.mark.passage for w in windows if w.mark.passage} <= {
        h.passage_sha256 for h in hidden
    }:
        raise ValueError("a chunk is marked with a hidden passage the spans do not hold")
    spans = sorted(blanks)
    cuts = [0, *(w.start for w in windows[1:]), len(text)]
    held: list[list[HiddenSpan]] = [[] for _ in windows]
    for h in hidden:
        held[min(bisect_right(cuts, h.start), len(windows)) - 1].append(h)
    out: list[Segment] = []
    for i, (w, a, b) in enumerate(zip(windows, cuts[:-1], cuts[1:], strict=True)):
        out.append(
            Segment(
                chunk=i,
                chunk_count=len(windows),
                window_start=w.start,
                window_end=w.end,
                text=text[a:b],
                path=w.path,
                speakers=w.speakers,
                blanks=tuple((max(s, a), min(e, b)) for s, e in spans if s < b and e > a),
                hidden=w.mark.hidden,
                hidden_reason=w.mark.reason,
                hidden_passage=passage_id(w.mark.passage),
                spans=tuple(held[i]),
                depth=w.depth,
                section_idx=w.section_idx,
                noise=w.noise,
                keys=() if w.mark.reason == HELD else w.keys,
            )
        )
    return out


def of_chunks(
    content: str,
    chunks: Sequence[Chunk],
    marks: Sequence[ChunkMark] | None = None,
    hidden: Sequence[HiddenSpan] = (),
    noise: Sequence[bool] | None = None,
) -> list[Segment]:
    """The segments of a document the text chunker cut (`chunk_document`): each chunk's
    window at its `char_start` with its heading's level and index and its keys, the marker
    lines the chunker blanks, each chunk's mark of `marks` (None: every chunk visible) and
    noise label of `noise` (None: none is), and the text's hidden passages `hidden`."""
    windows = [
        ChunkWindow(
            c.char_start,
            c.char_start + len(c.text),
            c.section_path,
            c.speakers,
            m,
            depth=c.section_depth,
            section_idx=c.section_idx,
            noise=n,
            keys=c.keys,
        )
        for c, m, n in zip(
            chunks, marks or [VISIBLE] * len(chunks), noise or [False] * len(chunks), strict=True
        )
    ]
    lines = [(o, o + len(line)) for o, line in marker_lines(content)]
    return split(content, windows, lines, hidden)


def of_blocks(
    content: str,
    chunks: Sequence[StructuralChunk],
    marks: Sequence[ChunkMark] | None = None,
    hidden: Sequence[HiddenSpan] = (),
    noise: Sequence[bool] | None = None,
) -> list[Segment]:
    """The segments of an extracted file's text (`ingest_run.render_text`), cut by the
    chunks of its blocks (`chunk_artifact`), each found in the text from just past where the
    chunk before starts, as the write finds a chunk's passages (`hidden_text.locate`), with
    its keys, the text's hidden passages `hidden` and each chunk's noise label of `noise`. A
    block's heading level is its path's length and its index 0, as its chunk row records
    them (`StructuralChunk.meta`). ValueError when a chunk's text is not found there."""
    windows: list[ChunkWindow] = []
    after = 0
    labels = noise or [False] * len(chunks)
    for c, m, n in zip(chunks, marks or [VISIBLE] * len(chunks), labels, strict=True):
        at = content.find(c.text, after)
        if at < 0:
            raise ValueError("an extracted chunk's text is not in its document's text")
        path = c.section_path
        windows.append(
            ChunkWindow(at, at + len(c.text), path, mark=m, depth=len(path), noise=n, keys=c.keys)
        )
        after = at + 1
    return split(content, windows, hidden=hidden)


def remarked(
    content: str,
    stored: Sequence[Segment],
    marks: Sequence[ChunkMark],
    hidden: Sequence[HiddenSpan] = (),
) -> list[Segment]:
    """A version's segments `stored` cut again at their windows over `content`, its text,
    each chunk with its keys, its mark of `marks` and the text's hidden passages `hidden`: a
    hidden-text recheck's copy of the live version's chunks with their new marks
    (`ingest_run._rechunk_or_reflag`)."""
    windows = [
        ChunkWindow(
            s.window_start,
            s.window_end,
            s.path,
            s.speakers,
            m,
            depth=s.depth,
            section_idx=s.section_idx,
            noise=s.noise,
            keys=s.keys,
        )
        for s, m in zip(stored, marks, strict=True)
    ]
    return split(content, windows, sorted({b for s in stored for b in s.blanks}), hidden)


def marks(stored: Sequence[Segment]) -> list[ChunkMark]:
    """Each chunk's hidden-text mark as a version's segments `stored` hold it, its passage
    named by the hidden span whose id it holds: with these, `remarked` cuts the version
    again as it is stored (a move's copy)."""
    named = {passage_id(h.passage_sha256): h.passage_sha256 for s in stored for h in s.spans}
    return [
        ChunkMark(reason=s.hidden_reason, passage=named.get(s.hidden_passage, ""), hidden=s.hidden)
        for s in stored
    ]


def join(segments: Sequence[Segment]) -> str:
    """The document's text: its segments' text in chunk order."""
    return "".join(s.text for s in segments)


def _shown(s: Segment) -> str:
    """The segment's text as its windows read it, each blank span as spaces."""
    text = s.text
    for a, b in s.blanks:
        text = text[: a - s.start] + " " * (b - a) + text[b - s.start :]
    return text


def window_text(segments: Sequence[Segment], i: int) -> str:
    """Chunk i's window text, its chunk's text, from segment i and the segments after it up
    to its window's end. `segments` are a version's, in chunk order."""
    first = segments[i]
    parts = []
    for s in segments[i:]:
        if s.chunk > first.chunk and s.start >= first.window_end:
            break
        parts.append(_shown(s))
    return "".join(parts)[first.window_start - first.start : first.window_end - first.start]


def window(segments: Sequence[Segment], i: int, context: WindowContext) -> str:
    """Chunk i's embedding input as the write builds it (`chunking.embedding_text`): its
    context, of `context` (`chunking.window_context` of the document's window spec), then
    its window text."""
    s = segments[i]
    return embedding_text(context(s.path, s.speakers), window_text(segments, i))


def reach(found: Mapping[int, Segment], i: int) -> tuple[list[Segment], int | None]:
    """The segments of chunk i's window that `found` (opened segments of its version, by
    chunk) holds, from segment i on, and the next chunk the window reaches that `found`
    lacks: None when they are the whole window. Segment j follows into the window while the
    one before it ends before the window does, since the segments tile the text."""
    first = found[i]
    window = [first]
    while window[-1].end < first.window_end and window[-1].chunk + 1 < first.chunk_count:
        after = found.get(window[-1].chunk + 1)
        if after is None:
            return window, window[-1].chunk + 1
        window.append(after)
    return window, None


def stored_input(window: Sequence[Segment]) -> str:
    """A chunk's embedding input as its write embedded it, from its window's segments
    (`reach`): its segment's context, then its window text."""
    return embedding_text(window[0].context, window_text(window, 0))


def _place(org_id: int, ns_id: int, doc_key: bytes, content_version: int, chunk: int) -> bytes:
    return content_seal.place("segments", "enc", org_id, ns_id, doc_key, content_version, chunk)


def seal(
    segments: Sequence[Segment],
    key: DocumentKey,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
    contexts: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Each of a version's segments as its `segments` row holds it beside the version's key
    and identity columns: its chunk, the version's chunk count, its window's start and end,
    where its text ends, its chunk's hidden-text mark, and `enc`, its text sealed under
    `key` at its own place (`content_seal.seal_bytes`) with its heading path, level and
    index, its noise label, its speakers, its chunk's keys, the spans it blanks and the
    hidden passages that start in it, each left out when empty, and its chunk's embedding
    context of `contexts` (one a segment, or none)."""
    rows: list[dict[str, Any]] = []
    for i, s in enumerate(segments):
        payload: dict[str, Any] = {"text": s.text}
        if contexts and contexts[i]:
            payload["context"] = contexts[i]
        if s.path:
            payload["path"] = list(s.path)
        if s.depth:
            payload["depth"] = s.depth
        if s.section_idx:
            payload["section_idx"] = s.section_idx
        if s.noise:
            payload["noise"] = True
        if s.speakers:
            payload["speakers"] = list(s.speakers)
        if s.keys:
            payload["keys"] = list(s.keys)
        if s.blanks:
            payload["blanks"] = [list(b) for b in s.blanks]
        if s.spans:
            payload["hidden"] = [h.to_dict() for h in s.spans]
        at = _place(org_id, ns_id, doc_key, content_version, s.chunk)
        rows.append(
            {
                "chunk": s.chunk,
                "chunk_count": s.chunk_count,
                "window_start": s.window_start,
                "window_end": s.window_end,
                "text_end": s.end,
                "enc": content_seal.seal_bytes(payload, key, at),
                "hidden": s.hidden,
                "hidden_reason": s.hidden_reason,
                "hidden_passage": s.hidden_passage,
            }
        )
    return rows


def opened(
    rows: Sequence[Mapping[str, Any]],
    key: DocumentKey,
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    content_version: int,
) -> list[Segment]:
    """The segments of some of a version's rows as `seal` sealed them, in chunk order: each
    row's `enc` opened under `key` at its own place. `whole` says whether they are all a
    read needs; `content_seal.SealBroken` when one does not open."""
    out: list[Segment] = []
    for r in sorted(rows, key=lambda r: int(r["chunk"])):
        chunk = int(r["chunk"])
        at = _place(org_id, ns_id, doc_key, content_version, chunk)
        payload = content_seal.unseal_bytes(bytes(r["enc"]), key, at)
        out.append(
            Segment(
                chunk=chunk,
                chunk_count=int(r["chunk_count"]),
                window_start=int(r["window_start"]),
                window_end=int(r["window_end"]),
                text=payload["text"],
                path=tuple(payload.get("path", ())),
                speakers=tuple(payload.get("speakers", ())),
                blanks=tuple((int(a), int(b)) for a, b in payload.get("blanks", ())),
                hidden=int(r["hidden"]),
                hidden_reason=str(r["hidden_reason"]),
                hidden_passage=int(r["hidden_passage"]),
                spans=tuple(HiddenSpan(**h) for h in payload.get("hidden", ())),
                context=payload.get("context", ""),
                depth=int(payload.get("depth", 0)),
                section_idx=int(payload.get("section_idx", 0)),
                noise=bool(payload.get("noise", False)),
                keys=tuple(payload.get("keys", ())),
            )
        )
    return out


def whole(found: Sequence[Segment], held: int, chars: int | None = None) -> bool:
    """Whether a version is whole: `held`, how many distinct chunks of it its shard holds,
    is its chunk count, and `found`, some of its segments in chunk order, are each of its
    chunks once from 0, or, given `chars`, the chunks from 0 that hold its first `chars`
    characters (all of a shorter text). A version its write left short, or a row stored
    twice, is not, though a preview opens none of its missing rows."""
    counts = {s.chunk_count for s in found}
    if len(counts) != 1 or [s.chunk for s in found] != list(range(len(found))):
        return False
    count = counts.pop()
    if held != count:
        return False
    return len(found) == count or (chars is not None and len(join(found)) >= chars)

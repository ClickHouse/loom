"""Structure-aware chunking for the knowledge plane.

A length window cut across a heading mixes two sections and throws away the
one piece of global structure a document carries for free. Here a document
is first split on its headings (Markdown ATX `#..######`, Setext underlines,
and HTML `<h1>..<h6>`) into sections, each carrying the breadcrumb of
headings above it, and only then windowed *inside* each section with the
configured size and stride. A document with no headings is windowed over its
whole text.

Each chunk records its section path, depth and ordinal in `meta`, which the
ingest path stores as `chunk_metadata`. Its breadcrumb, with the document title
and description, is the chunk's context (`chunk_context`): stored as the
chunk's `context`, it heads the embedded text and is scored by the lexical leg.
The stored `content` is the chunk text alone, so snippets read as plain text.

Pure and I/O-free.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

from server.knowledge.domain.section_split import SEPARATOR, blank_markers, detect_sections


@dataclass(frozen=True)
class Chunk:
    idx: int
    text: str
    section_path: tuple[str, ...] = ()
    section_depth: int = 0
    section_idx: int = 0
    char_start: int = 0

    @property
    def breadcrumb(self) -> str:
        return SEPARATOR.join(self.section_path)

    @property
    def keys(self) -> tuple[str, ...]:
        """A text chunk has no exact lookup keys."""
        return ()

    @property
    def meta(self) -> dict[str, object]:
        if not self.section_path:
            return {}
        return {
            "section_path": list(self.section_path),
            "section_depth": self.section_depth,
            "section_idx": self.section_idx,
            "char_start": self.char_start,
        }


def chunk_context(title: str, description: str, breadcrumb: str) -> str:
    """What a chunk is about beyond its own text: the document title, description and
    the chunk's section breadcrumb, one per line, the empty ones left out. Both search
    legs read it: it heads the embedded text and the lexical leg scores it. A first
    heading that repeats the title stays; the repeat acts as a title boost."""
    parts = [p.strip() for p in (title, description, breadcrumb)]
    return "\n".join(p for p in parts if p)


def embedding_text(context: str, text: str) -> str:
    """The text a chunk's vector is computed from: its context, a blank line, its text."""
    return f"{context}\n\n{text}" if context else text


def window(text: str, *, size: int, stride: int, base: int = 0) -> list[tuple[int, str]]:
    """Fixed windows over `text`, as (char_start, text)."""
    if size <= 0 or stride <= 0 or len(text) <= size:
        return [(base, text)]
    out: list[tuple[int, str]] = []
    pos = 0
    while pos < len(text):
        out.append((base + pos, text[pos : pos + size]))
        if pos + size >= len(text):
            break
        pos += stride
    return out


def chunk_document(
    content: str,
    *,
    size: int,
    stride: int,
) -> list[Chunk]:
    """Chunk a document: split on headings, then window inside each section.
    A document without headings is windowed over its whole text. Loom marker
    lines are blanked first, offsets kept: they are instructions, not text.
    Chunk indices are dense and in document order."""
    text = blank_markers(content)
    sections = detect_sections(text)
    if not sections:
        return [
            Chunk(idx=i, text=t, char_start=s)
            for i, (s, t) in enumerate(window(text, size=size, stride=stride))
        ]
    chunks: list[Chunk] = []
    for sec in sections:
        body = "\n".join(sec.lines)
        # Strip the blank padding around a section body but keep offsets honest.
        lead = len(body) - len(body.lstrip("\n"))
        body = body.strip("\n")
        if not body.strip():
            continue
        for start, piece in window(body, size=size, stride=stride, base=sec.start + lead):
            chunks.append(
                Chunk(
                    idx=len(chunks),
                    text=piece,
                    section_path=sec.path,
                    section_depth=sec.depth,
                    section_idx=sec.idx,
                    char_start=start,
                )
            )
    if not chunks:  # headings only, no body anywhere: keep the document as one chunk
        return [Chunk(idx=0, text=text)]
    return chunks


class OutlineEntry(TypedDict):
    path: list[str]
    title: str
    depth: int
    chunk_idxs: list[int]


def outline(chunks: list[Chunk]) -> list[OutlineEntry]:
    """The document's table of contents as seen through its chunks: one entry
    per section, in document order, with chunk indices. Sibling headings with one
    title are separate entries."""
    seen: dict[tuple[tuple[str, ...], int], OutlineEntry] = {}
    for c in chunks:
        if not c.section_path:
            continue
        entry = seen.get((c.section_path, c.section_idx))
        if entry is None:
            entry = OutlineEntry(
                path=list(c.section_path),
                title=c.section_path[-1],
                depth=c.section_depth,
                chunk_idxs=[],
            )
            seen[c.section_path, c.section_idx] = entry
        entry["chunk_idxs"].append(c.idx)
    return list(seen.values())


__all__ = [
    "Chunk",
    "OutlineEntry",
    "chunk_context",
    "embedding_text",
    "window",
    "chunk_document",
    "outline",
]

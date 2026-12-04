"""The citation check against text the chunkers cut: every span of whole words of a
chunk is found in its own document, a span that takes in a word a chunk edge cut is not,
and how often a retyped span is not.

The seven files of `tests/unit/fixtures/knowledge/` go through both write paths: as text
(`chunk_document`, what `knowledge.add` runs) and as an extracted file (the reference
extractor, `chunk_artifact`, and `render_text` for the document's text, what
`knowledge.ingest` runs). Spans of 12 to 200 characters are sampled from every chunk
with a fixed seed. The formats are SQL, TOML, HTML and Markdown; no PDF, DOCX, PPTX,
XLSX, CSV or Parquet file is among the fixtures.

Run with `-s` to print the tables.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from loom_extractor import extract
from server.knowledge.api.models_citations import MIN_QUOTE_CHARS
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.citations import compared_text, locate
from server.knowledge.domain.extract import parse_artifact, structural

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "knowledge"
# The default chunk size and stride, and a window small enough that chunk edges cut
# these short files mid-line.
WINDOWS = ((1500, 1230), (120, 90))
SPANS_PER_CHUNK = 12
MAX_SPAN_CHARS = 200
SEED = 7
_WORD = re.compile(r"\S+")


@dataclass(frozen=True)
class Span:
    format: str
    path: str  # `text` or `extracted`
    document: str  # in the compared form
    text: str  # as the chunk holds it


def _documents() -> Iterator[tuple[str, str, str, list[str]]]:
    """(format, path, document text, chunk texts) for each fixture on each write path
    and at each window."""
    for file in sorted(FIXTURES.iterdir()):
        raw = file.read_bytes()
        artifact = extract(raw, file.name)
        parsed = parse_artifact(artifact.to_json(), fmt=artifact.format, max_bytes=1 << 30)
        content = raw.decode("utf-8")
        for size, stride in WINDOWS:
            plain = chunk_document(content, size=size, stride=stride)
            yield artifact.format, "text", content, [c.text for c in plain]
            cut = structural.chunk_artifact(parsed, size=size, stride=stride)
            yield artifact.format, "extracted", render_text(parsed), [c.text for c in cut]


def _spans() -> list[Span]:
    """Runs of the words a chunk holds between spaces, its first and its last left out:
    a chunk edge can cut those inside a word."""
    rng = random.Random(SEED)
    out: list[Span] = []
    for fmt, path, document, chunks in _documents():
        compared = compared_text(document)
        for chunk in chunks:
            words = [m.span() for m in _WORD.finditer(chunk)][1:-1]
            taken = 0
            for _ in range(SPANS_PER_CHUNK * 8 if words else 0):
                first = rng.randrange(len(words))
                longest = rng.randint(MIN_QUOTE_CHARS, MAX_SPAN_CHARS)
                last = first
                while last + 1 < len(words) and words[last + 1][1] - words[first][0] <= longest:
                    last += 1
                text = chunk[words[first][0] : words[last][1]]
                if not MIN_QUOTE_CHARS <= len(compared_text(text)) <= MAX_SPAN_CHARS:
                    continue
                out.append(Span(fmt, path, compared, text))
                taken += 1
                if taken == SPANS_PER_CHUNK:
                    break
    return out


def test_every_span_of_whole_words_is_found_in_its_document() -> None:
    """Whole words copied from a chunk are in the document the chunk was cut from, on
    both write paths. Any miss fails."""
    spans = _spans()
    counts: dict[tuple[str, str], list[int]] = {}
    missed: list[Span] = []
    for span in spans:
        tally = counts.setdefault((span.format, span.path), [0, 0])
        tally[0] += 1
        if not locate(span.document, compared_text(span.text)):
            tally[1] += 1
            missed.append(span)
    print("\nspans of whole words, by format and write path: sampled, missed")
    for (fmt, path), (sampled, miss) in sorted(counts.items()):
        print(f"  {fmt:<9} {path:<10} {sampled:>5} {miss:>4}")
    assert {fmt for fmt, _ in counts} == {"sql", "toml", "html", "markdown"}
    assert {path for _, path in counts} == {"text", "extracted"}
    assert all(sampled >= 20 for sampled, _ in counts.values()), counts
    assert not missed, [(s.format, s.path, s.text) for s in missed[:5]]


def _joins(a: str, b: str) -> bool:
    """Whether two neighbouring characters are of one word."""
    return all(c.isalnum() or c == "_" for c in (a, b)) and bool(a) and bool(b)


def test_a_quote_that_takes_in_a_word_a_chunk_edge_cut_is_the_known_miss() -> None:
    """A chunk is a window of characters, so it can start or end inside a word. A quote
    that takes in that piece of a word is not the document's words; the same quote
    without the piece is."""
    edges = cut = 0
    for file in sorted(FIXTURES.iterdir()):
        content = file.read_text(encoding="utf-8")
        compared = compared_text(content)
        for chunk in chunk_document(content, size=WINDOWS[1][0], stride=WINDOWS[1][1]):
            words = [m.span() for m in _WORD.finditer(chunk.text)]
            end = chunk.char_start + len(chunk.text)
            for at_start in (True, False):
                edges += 1
                inside = (
                    _joins(content[chunk.char_start - 1 : chunk.char_start], chunk.text[:1])
                    if at_start
                    else _joins(chunk.text[-1:], content[end : end + 1])
                )
                if not inside or len(words) < 6:
                    continue
                # Five words from the edge, then the same less the word the edge cut.
                taken = words[:5] if at_start else words[-5:]
                whole = taken[1:] if at_start else taken[:-1]
                with_piece = compared_text(chunk.text[taken[0][0] : taken[-1][1]])
                without = compared_text(chunk.text[whole[0][0] : whole[-1][1]])
                if len(without) < MIN_QUOTE_CHARS:
                    continue
                cut += 1
                assert locate(compared, with_piece) == "", with_piece
                assert locate(compared, without), without
    print(f"\nchunk edges at a {WINDOWS[1][0]}-character window: {edges}, inside a word: {cut}")
    assert (edges, cut) == (46, 12)


_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_STRONG = re.compile(r"(\*\*|__)(?=\S)(.+?)(?<=\S)\1")
_EMPHASIS = re.compile(r"(?<![\w*])([*_])(?=\S)(.+?)(?<=\S)\1(?![\w*])")
_CODE = re.compile(r"`+([^`]+)`+")


def _first_letter_case(text: str) -> str:
    for n, char in enumerate(text):
        if char.swapcase() != char:
            return text[:n] + char.swapcase() + text[n + 1 :]
    return text


def _without_markup(text: str) -> str:
    text = _LINK.sub(r"\1", text)
    text = _STRONG.sub(r"\2", text)
    text = _EMPHASIS.sub(r"\2", text)
    return _CODE.sub(r"\1", text)


def _with_ellipsis(text: str) -> str:
    """The middle third left out, as a model shortens a long quote."""
    words = compared_text(text).split(" ")
    if len(words) < 6:
        return text
    third = len(words) // 3
    return " ".join([*words[:third], "...", *words[-third:]])


# What a model does to a quote it retypes instead of copying.
TRANSFORMATIONS: dict[str, Callable[[str], str]] = {
    "straight for curly quote marks": lambda t: t.translate(
        {0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'}
    ),
    "a hyphen for a dash": lambda t: t.replace("–", "-").replace("—", "-"),
    "the first letter's case changed": _first_letter_case,
    "the whole quote's case changed": lambda t: t.lower() if t != t.lower() else t.upper(),
    "trailing punctuation dropped": lambda t: t.rstrip().rstrip(".,;:!?)"),
    "Markdown emphasis, code or link markup removed": _without_markup,
    "a soft hyphen or zero-width character removed": lambda t: re.sub("[­​‌‍﻿]", "", t),
    "a hyphenated line break joined": lambda t: re.sub(r"(\w)-[ \t]*\n\s*(\w)", r"\1\2", t),
    "an ellipsis for the middle of the quote": _with_ellipsis,
}
# For each transformation, the sampled spans it changes and, of those, the ones the
# check then misses. The check is exact, so a changed span misses unless its new form is
# elsewhere in the document; a change to these figures is a change to the matcher, the
# chunkers or the fixtures.
MISSES: dict[str, tuple[int, int]] = {
    "straight for curly quote marks": (0, 0),
    "a hyphen for a dash": (0, 0),
    "the first letter's case changed": (948, 948),
    "the whole quote's case changed": (948, 948),
    "trailing punctuation dropped": (120, 0),
    "Markdown emphasis, code or link markup removed": (0, 0),
    "a soft hyphen or zero-width character removed": (0, 0),
    "a hyphenated line break joined": (0, 0),
    "an ellipsis for the middle of the quote": (410, 410),
}


def test_miss_rate_by_transformation() -> None:
    """Each transformation's counts over the sampled spans are the ones pinned above."""
    spans = _spans()
    assert len(spans) == 948
    print(f"\nmiss by transformation, over {len(spans)} spans: changed, then missed")
    got: dict[str, tuple[int, int]] = {}
    for name, change in TRANSFORMATIONS.items():
        changed = missed = 0
        for span in spans:
            before = compared_text(span.text)
            after = compared_text(change(span.text))
            if after == before:
                continue
            changed += 1
            missed += not locate(span.document, after)
        print(f"  {name:<48} {changed:>5} {missed:>5}")
        got[name] = (changed, missed)
    assert got == MISSES

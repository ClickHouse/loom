"""The citation check against text the chunkers cut: every verbatim span of a chunk is
found in its own document, and how often a retyped span is not.

The seven files of `tests/unit/fixtures/knowledge/` go through both write paths: as text
(`chunk_document`, what `knowledge.add` runs) and as an extracted file (the reference
extractor, `chunk_artifact`, and `render_text` for the document's text, what
`knowledge.ingest` runs). Spans of 12 to 200 characters are sampled from every chunk
with a fixed seed. The formats are SQL, TOML, HTML and Markdown; no PDF, DOCX, PPTX,
XLSX, CSV or Parquet file is among the fixtures.

Run with `-s` to print the two tables.
"""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from loom_extractor import extract
from server.core.hashing import canonical_document_text
from server.knowledge.app.ingest_run import render_text
from server.knowledge.domain.chunking import chunk_document
from server.knowledge.domain.citations import locate
from server.knowledge.domain.extract import parse_artifact, structural
from server.memory.domain.decision_extract import MIN_SPAN_CHARS

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "knowledge"
# The default chunk size and stride, and a window small enough that chunk edges cut
# these short files mid-line.
WINDOWS = ((1500, 1230), (120, 90))
SPANS_PER_CHUNK = 12
SEED = 7


@dataclass(frozen=True)
class Span:
    format: str
    path: str  # `text` or `extracted`
    document: str  # canonical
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
    rng = random.Random(SEED)
    out: list[Span] = []
    for fmt, path, document, chunks in _documents():
        canonical = canonical_document_text(document)
        for chunk in chunks:
            if len(canonical_document_text(chunk)) < MIN_SPAN_CHARS:
                continue  # nothing in it is long enough to cite
            taken = 0
            for _ in range(SPANS_PER_CHUNK * 8):
                length = rng.randint(MIN_SPAN_CHARS, min(200, max(MIN_SPAN_CHARS, len(chunk))))
                start = rng.randint(0, max(0, len(chunk) - length))
                text = chunk[start : start + length]
                if len(canonical_document_text(text)) < MIN_SPAN_CHARS:
                    continue
                out.append(Span(fmt, path, canonical, text))
                taken += 1
                if taken == SPANS_PER_CHUNK:
                    break
    return out


def test_every_verbatim_span_is_found_in_its_document() -> None:
    """A span copied from a chunk is in the document the chunk was cut from, on both
    write paths, whatever the chunk edges cut. Any miss fails."""
    spans = _spans()
    counts: dict[tuple[str, str], list[int]] = {}
    missed: list[Span] = []
    for span in spans:
        tally = counts.setdefault((span.format, span.path), [0, 0])
        tally[0] += 1
        if not locate(span.document, canonical_document_text(span.text)):
            tally[1] += 1
            missed.append(span)
    print("\nverbatim spans, by format and write path: sampled, missed")
    for (fmt, path), (sampled, miss) in sorted(counts.items()):
        print(f"  {fmt:<9} {path:<10} {sampled:>5} {miss:>4}")
    assert {fmt for fmt, _ in counts} == {"sql", "toml", "html", "markdown"}
    assert {path for _, path in counts} == {"text", "extracted"}
    assert all(sampled >= 20 for sampled, _ in counts.values()), counts
    assert not missed, [(s.format, s.path, s.text) for s in missed[:5]]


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
    words = canonical_document_text(text).split(" ")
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


def test_miss_rate_by_transformation() -> None:
    """How many sampled spans each transformation changes, and how many of the changed
    ones the check then misses. A report, with no threshold: the check is exact, so a
    changed span misses unless its new form is elsewhere in the document."""
    spans = _spans()
    print(f"\nmiss by transformation, over {len(spans)} spans: changed, then missed")
    for name, change in TRANSFORMATIONS.items():
        changed = missed = 0
        for span in spans:
            before = canonical_document_text(span.text)
            after = canonical_document_text(change(span.text))
            if after == before:
                continue
            changed += 1
            missed += not locate(span.document, after)
        print(f"  {name:<48} {changed:>5} {missed:>5}")
        # An unchanged span is found (the test above), so only a changed one can miss.
        assert missed <= changed
    # Cutting a quote short leaves words the document holds: never a miss.
    cut = TRANSFORMATIONS["trailing punctuation dropped"]
    assert all(locate(s.document, canonical_document_text(cut(s.text))) for s in spans)

"""Text an original file hid from its readers, and what each read serves of it.

An extractor marks the blocks a reader of the original does not see (white text, a
hidden run, invisible PDF text) with `attrs.hidden_text = {reason, place}`; a hidden
PPTX slide or XLSX sheet keeps its boolean `attrs.hidden`. The renderers join an
artifact's blocks through `join_parts`, which records each marked block's span over the
joined text, and a document row stores those spans (`hidden_json`) beside its text.
Default reads serve the text without the passages a detected reason hid (`served`); a
hidden slide or sheet is served, labelled. Spans are verified against the text at every
read, and a document whose spans do not verify serves as if it held none.

Offsets are code points of the stored text, end exclusive. Pure: no I/O.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from server.knowledge.domain import section_split

if TYPE_CHECKING:
    from server.knowledge.domain.extract.artifact import Locator

LABELLED_ONLY: frozenset[str] = frozenset({"hidden_slide", "hidden_sheet"})  # served, labelled
DETECTED: frozenset[str] = frozenset(
    {
        "vanish",
        "spec_vanish",
        "web_hidden",
        "low_contrast",
        "tiny_font",
        "hidden_attribute",
        "display_none",
        "visibility_hidden",
        "font_size_zero",
        "opacity_zero",
        "color_matches_background",
        "render_mode_invisible",
    }
)
REASONS: frozenset[str] = DETECTED | LABELLED_ONLY
CHECKED_FORMATS: tuple[str, ...] = ("docx", "html", "pdf")
PLACE_CHARS_MAX = 200  # not a setting: the contract's bound on `place`
SEPARATOR = "\n\n"  # what both renderers join parts with, and what `served` removes
_LABELS: Mapping[str, str] = {
    "vanish": "hidden text",
    "spec_vanish": "hidden text",
    "web_hidden": "hidden on the web",
    "low_contrast": "white text",
    "tiny_font": "tiny text",
    "hidden_attribute": "hidden element",
    "display_none": "hidden element",
    "visibility_hidden": "hidden element",
    "font_size_zero": "zero-size text",
    "opacity_zero": "transparent text",
    "color_matches_background": "white text",
    "render_mode_invisible": "invisible text",
    "hidden_slide": "hidden slide",
    "hidden_sheet": "hidden sheet",
}
_SPAN_KEYS = frozenset({"passage_sha256", "reason", "place", "start", "end"})


@dataclass(frozen=True)
class HiddenSpan:
    passage_sha256: str
    reason: str
    place: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "end": self.end,
            "passage_sha256": self.passage_sha256,
            "place": self.place,
            "reason": self.reason,
            "start": self.start,
        }


@dataclass(frozen=True)
class Part:
    """One rendered block, as a renderer joins it."""

    text: str
    reason: str = ""  # '' visible
    place: str = ""
    key: str = ""  # the block id (structural chunks map to it)


@dataclass(frozen=True)
class Rendered:
    content: str
    spans: tuple[HiddenSpan, ...]
    marks: Mapping[str, tuple[str, str]]  # block id -> (reason, passage_sha256)


@dataclass(frozen=True)
class HiddenMarks:
    """What a write stores of its text's hidden passages."""

    spans: tuple[HiddenSpan, ...]
    checked: bool

    def ranges(self) -> list[tuple[int, int]]:
        return [(s.start, s.end) for s in self.spans]

    def json(self) -> str:
        return spans_json(self.spans, checked=self.checked)


@dataclass(frozen=True)
class ChunkMark:
    reason: str = ""
    passage: str = ""
    hidden: int = 0


VISIBLE = ChunkMark()


@dataclass(frozen=True)
class ServedPassage:
    passage_sha256: str
    reason: str
    label: str
    place: str
    start: int
    end: int
    excluded: bool


@dataclass(frozen=True)
class Served:
    text: str
    omitted: int  # passages left out
    passages: tuple[ServedPassage, ...]  # those present in `text`, offsets into it
    stale: bool  # the stored spans did not verify: `text` is the stored text
    # The ranges of the stored text left out (each passage with its separator), in order.
    cuts: tuple[tuple[int, int], ...] = ()


def passage_sha256(text: str) -> str:
    """A passage's hash: `section_split.body_sha256` (NFC, whitespace collapsed), so the
    same text extracted again hashes the same."""
    return section_split.body_sha256(text)


def label(reason: str) -> str:
    """What a read prints beside a passage the original hid; a reason a later build
    stored reads as hidden text."""
    return f"[hidden in the original: {_LABELS.get(reason, 'hidden text')}]"


def check_block_attrs(attrs: Mapping[str, Any], kind: str) -> tuple[str, str] | None:
    """The (attrs key, rule) a block's hidden-text attrs break, None when they hold: a
    `hidden_text` that is not an object of exactly `reason` and `place`, an unknown
    reason, a place that is not a string of at most PLACE_CHARS_MAX characters, or a
    hidden heading (its text would title the sections under it)."""
    if "hidden_text" not in attrs:
        return None
    mark = attrs["hidden_text"]
    if not isinstance(mark, dict) or set(mark) != {"reason", "place"}:
        return "hidden_text", "is not an object of reason and place"
    reason, place = mark["reason"], mark["place"]
    if not isinstance(reason, str) or reason not in DETECTED:
        return "hidden_text.reason", f"{str(reason)[:40]!r} is not a hidden-text reason"
    if not isinstance(place, str) or len(place) > PLACE_CHARS_MAX:
        return "hidden_text.place", f"is not a string of at most {PLACE_CHARS_MAX} characters"
    if kind == "heading":
        return "hidden_text", "marks a heading; hidden text is a paragraph"
    return None


def block_mark(fmt: str, attrs: Mapping[str, Any], locator: Locator) -> tuple[str, str] | None:
    """(reason, place) of a block the original hid; None for a visible one."""
    mark = attrs.get("hidden_text")
    if isinstance(mark, dict):
        return str(mark["reason"]), str(mark["place"])
    if attrs.get("hidden") is True:
        if fmt == "pptx":
            return "hidden_slide", f"slide {locator.page_start}"
        if fmt == "xlsx":
            return "hidden_sheet", f"sheet {locator.sheet}"
    return None


def join_parts(parts: Sequence[Part]) -> Rendered:
    """The parts with text joined by SEPARATOR, a span over exactly each marked part's
    text, and each marked part's (reason, passage hash) by its key."""
    pieces: list[str] = []
    spans: list[HiddenSpan] = []
    marks: dict[str, tuple[str, str]] = {}
    at = 0
    for p in parts:
        if not p.text.strip():
            continue
        if pieces:
            pieces.append(SEPARATOR)
            at += len(SEPARATOR)
        if p.reason:
            sha = passage_sha256(p.text)
            spans.append(HiddenSpan(sha, p.reason, p.place, at, at + len(p.text)))
            if p.key:
                marks[p.key] = (p.reason, sha)
        pieces.append(p.text)
        at += len(p.text)
    return Rendered("".join(pieces), tuple(spans), marks)


def spans_json(spans: Sequence[HiddenSpan], *, checked: bool) -> str:
    """`hidden_json`: '' when not checked and no span, else the spans as a JSON list,
    keys sorted."""
    if not checked and not spans:
        return ""
    return json.dumps([s.to_dict() for s in spans], sort_keys=True, separators=(",", ":"))


def _load(hidden_json: str) -> list[HiddenSpan] | None:
    """The spans `hidden_json` holds; None when it is not a list of well-formed spans."""
    if not hidden_json or hidden_json == "[]":
        return []
    try:
        raw = json.loads(hidden_json)
    except ValueError:
        return None
    if not isinstance(raw, list):
        return None
    out: list[HiddenSpan] = []
    for d in raw:
        if not isinstance(d, dict) or set(d) != _SPAN_KEYS:
            return None
        sha, reason, place = d["passage_sha256"], d["reason"], d["place"]
        start, end = d["start"], d["end"]
        if not (isinstance(sha, str) and isinstance(reason, str) and isinstance(place, str)):
            return None
        if type(start) is not int or type(end) is not int:
            return None
        out.append(HiddenSpan(sha, reason, place, start, end))
    return out


def spans_of(hidden_json: str) -> list[HiddenSpan]:
    """The spans `hidden_json` holds; [] for '', '[]' or a value that is not a list of
    well-formed spans."""
    return _load(hidden_json) or []


def verified(content: str, spans: Sequence[HiddenSpan]) -> bool:
    """Whether every span lies in `content`, in order and apart, with a known reason, and
    the text it covers hashes to its passage hash."""
    last, length = 0, len(content)
    for s in spans:
        placed = last <= s.start < s.end <= length and s.reason in REASONS
        if not placed or passage_sha256(content[s.start : s.end]) != s.passage_sha256:
            return False
        last = s.end
    return True


def excluded(span: HiddenSpan) -> bool:
    """Whether default reads leave the passage out: a detected reason, not a hidden slide
    or sheet."""
    return span.reason not in LABELLED_ONLY


def holds_hidden_text(hidden_json: str) -> bool:
    """Whether a row's original holds a passage default reads leave out, so only a person
    downloads its bytes. Unverified: those bytes do not change with the text. Spans that
    cannot be read count as such a passage."""
    spans = _load(hidden_json)
    return spans is None or any(excluded(s) for s in spans)


def _passage(s: HiddenSpan, start: int, *, excluded: bool) -> ServedPassage:
    end = start + s.end - s.start
    return ServedPassage(s.passage_sha256, s.reason, label(s.reason), s.place, start, end, excluded)


def _without(
    content: str, spans: Sequence[HiddenSpan]
) -> tuple[str, tuple[tuple[int, int], ...], tuple[ServedPassage, ...]]:
    """`content` with every excluded span cut out together with one separator beside it
    (the one before it while that one is still in the text, else the one after it), the
    ranges cut, and the kept spans re-offset into the result. One pass."""
    out: list[str] = []
    cuts: list[tuple[int, int]] = []
    kept: list[ServedPassage] = []
    pos = removed = 0
    sep = len(SEPARATOR)
    for s in spans:
        if not excluded(s):
            kept.append(_passage(s, s.start - removed, excluded=False))
            continue
        cut, end = s.start, s.end
        if cut - sep >= pos and content[cut - sep : cut] == SEPARATOR:
            cut -= sep
        elif content[end : end + sep] == SEPARATOR:
            end += sep
        out.append(content[pos:cut])
        cuts.append((cut, end))
        removed += end - cut
        pos = end
    out.append(content[pos:])
    return "".join(out), tuple(cuts), tuple(kept)


def served(content: str, hidden_json: str, *, include: bool = False) -> Served:
    """The text one read serves of a document: with `include` (a person's opt-in) the
    stored text, every passage listed; else the stored text without its excluded
    passages, the labelled ones listed. Spans that do not verify serve the stored text,
    no passage listed, `stale` set."""
    spans = _load(hidden_json)
    if spans is None or not verified(content, spans):
        return Served(content, 0, (), True)
    if include:
        passages = tuple(_passage(s, s.start, excluded=excluded(s)) for s in spans)
        return Served(content, 0, passages, False)
    text, cuts, kept = _without(content, spans)
    return Served(text, len(cuts), kept, False, cuts)


def served_slice(body: str, hidden_json: str, *, offset: int) -> Served:
    """`served` of `body`, a section's slice of the stored text from code point
    `offset`: the excluded spans over it removed, each verified against it. A span
    crossing the slice's edge does not verify: a record parsed with the spans blanked
    puts no section's edge inside a passage, but one parsed from the text with its
    passages in (an older build's) can. Spans that do not verify serve the stored slice,
    `stale` set."""
    spans = _load(hidden_json)
    if spans is None:
        return Served(body, 0, (), True)
    end = offset + len(body)
    over = [
        replace(s, start=s.start - offset, end=s.end - offset)
        for s in spans
        if s.start < end and s.end > offset
    ]
    if not verified(body, over):
        return Served(body, 0, (), True)
    text, cuts, kept = _without(body, over)
    return Served(text, len(cuts), kept, False, cuts)


def labelled(s: Served) -> str:
    """`s.text` with each passage it lists led by its label on a line of its own, as a
    chunk with a label is led by it."""
    parts: list[str] = []
    pos = 0
    for p in s.passages:
        parts += (s.text[pos : p.start], p.label, "\n")
        pos = p.start
    parts.append(s.text[pos:])
    return "".join(parts)


def without_hidden(content: str, spans: Sequence[HiddenSpan]) -> tuple[str, int]:
    """`content` without the excluded `spans` (already verified), and how many."""
    text, cuts, _ = _without(content, spans)
    return text, len(cuts)


def blank_ranges(text: str, ranges: Sequence[tuple[int, int]]) -> str:
    """`text` with every character of `ranges` but the newline replaced by a space:
    offsets and line numbers kept."""
    if not ranges:
        return text
    parts: list[str] = []
    pos = 0
    for start, end in ranges:
        parts += (text[pos:start], "".join(c if c == "\n" else " " for c in text[start:end]))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def row_ranges(row: Any) -> list[tuple[int, int]]:
    """The ranges a document row's parse record and sections are computed with: its
    stored spans when they verify against its text, else none. Its chunks were cut with
    the same ranges as `apart`."""
    spans = spans_of(row.hidden_json)
    return [(s.start, s.end) for s in spans] if verified(row.content, spans) else []


def row_shape(row: Any) -> str:
    """A document row's text with its `row_ranges` blanked: what the parse reads
    headings, markers and names in, so hidden text opens no section and names nothing."""
    return blank_ranges(row.content, row_ranges(row))


def mark_for(reason: str, passage: str) -> ChunkMark:
    """The mark of a chunk cut from one block: hidden when the reason is detected."""
    if not reason:
        return VISIBLE
    return ChunkMark(reason, passage, int(reason in DETECTED))


def chunk_marks(
    ranges: Sequence[tuple[int, int] | None], spans: Sequence[HiddenSpan]
) -> list[ChunkMark]:
    """Per chunk (its (start, end) in the text, or None when not located): the first span
    it overlaps names its reason and passage; it is hidden when it overlaps any excluded
    span (a chunk mixing visible and hidden text is left out). A chunk not located is
    hidden when any span is excluded."""
    ends = [s.end for s in spans]
    first_excluded = next((s for s in spans if excluded(s)), None)
    out: list[ChunkMark] = []
    for r in ranges:
        if r is None:
            out.append(
                ChunkMark(first_excluded.reason, first_excluded.passage_sha256, 1)
                if first_excluded is not None
                else VISIBLE
            )
            continue
        start, end = r
        i = bisect_right(ends, start)
        over = []
        while i < len(spans) and spans[i].start < end:
            over.append(spans[i])
            i += 1
        if not over:
            out.append(VISIBLE)
            continue
        hidden = int(any(excluded(s) for s in over))
        out.append(ChunkMark(over[0].reason, over[0].passage_sha256, hidden))
    return out


def stored(content: str, hidden_json: str, checked: int) -> HiddenMarks | None:
    """The marks a row of `content` stores: its spans and its checked flag when they
    verify; None when they do not, or when it holds no span and was not checked."""
    spans = _load(hidden_json)
    if spans is None or not verified(content, spans):
        return None
    if not spans and not checked:
        return None
    return HiddenMarks(tuple(spans), bool(checked))


def carried(prior: Any, content: str) -> HiddenMarks | None:
    """The marks a write of `content` keeps from `prior`, the live head it replaces: its
    stored marks when the text is the same; None otherwise."""
    if prior is None or prior.superseded_at is not None or prior.content != content:
        return None
    return stored(content, prior.hidden_json, prior.hidden_checked)


def preview(text: str, hidden_json: str) -> str:
    """A list preview (a prefix of the stored text) cut at the first excluded passage
    that starts inside it."""
    for s in spans_of(hidden_json):
        if s.start >= len(text):
            break
        if excluded(s):
            return text[: s.start].rstrip()
    return text

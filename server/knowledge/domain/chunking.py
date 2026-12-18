"""Structure-aware chunking for the knowledge plane, in windows of the embedder's tokens.

A length window cut across a heading mixes two sections and throws away the
one piece of global structure a document carries for free. Here a document
is first split on its headings (Markdown ATX `#..######`, Setext underlines,
and HTML `<h1>..<h6>`) into sections, each carrying the breadcrumb of
headings above it, and only then windowed *inside* each section. A document
with no headings is windowed over its whole text.

A window is sized in the serving embedder's tokens (`window_plan`): it holds at most its
budget by the embedder's own count of the text it embeds, its context included, so no
window passes the embedder's limit. Its end steps back to a paragraph, line, sentence or
word boundary near the longest end that fits, and the next window starts a share of its
length later (`stride_share`), past the word it would split.

Passages the original file hid (`apart`) are chunked on their own and never
read for headings, so a chunk is wholly hidden or wholly visible and hidden
text titles no section.

Each chunk records its section path, depth and ordinal, its token count and the
document's content class in `meta`, which the ingest path stores as `chunk_metadata`. Its
breadcrumb, with the document title and description, is the chunk's context
(`chunk_context`, cut to at most half a window when it is longer): stored as the chunk's
`context`, it heads the embedded text and is scored by the lexical leg. The stored
`content` is the chunk text alone, so snippets read as plain text.

Pure and I/O-free.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, TypedDict

from server.core.token_counter import TokenCounter, fit_text
from server.knowledge.domain.content_class import ContentClass
from server.knowledge.domain.hidden_text import blank_ranges
from server.knowledge.domain.section_split import (
    SEPARATOR,
    Section,
    blank_markers,
    detect_sections,
)

# The share of the embedder's limit a window keeps free: Loom's count and the provider's
# can differ by a few tokens.
WINDOW_MARGIN: Final = 0.1  # not a setting: a bound on tokenizer drift
HEADER_MAX_SHARE: Final = 0.5  # not a setting: a context holds at most half a window
SNAP_SHARE: Final = 0.15  # not a setting: how far back a window's end looks for a boundary
MAX_CHARS_PER_TOKEN: Final = 128  # not a setting: bounds one window's search, never its fit
MIN_WINDOW_TOKENS: Final = 32  # not a setting: the window settings' lower bound
_FIRST_CHARS_PER_TOKEN: Final = 4.0  # the first window's guess; later ones use the last's
# Where a window's end steps back to, best first: past a blank line, a line end, a
# sentence end, a space, a CJK comma.
_BOUNDARIES: Final = tuple(
    re.compile(p) for p in (r"\n\n", r"\n", r"[.!?] |[。！？]", r"\s", r"[、，]")
)
_SPACE: Final = re.compile(r"\s")


@dataclass(frozen=True, slots=True)
class TurnSpan:
    """One turn of a chat or a transcript: its characters, `char_end` exclusive, and who
    spoke it."""

    char_start: int
    char_end: int
    speaker: str


@dataclass(frozen=True, slots=True)
class Window:
    """One window of a planned text, in its offsets (`end` exclusive)."""

    start: int
    end: int
    # The context the window was counted with (`fit_header`): what is stored and embedded
    # before its text.
    header: str
    # Context and text as `embedding_text` joins them, by the embedder's own count.
    tokens: int
    speakers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class WindowSpec:
    """How one document is windowed: by whose count, into how many tokens, how far apart,
    and with which title and description in each window's context."""

    counter: TokenCounter
    budget_tokens: int
    stride_share: float
    content_class: ContentClass
    title: str = ""
    description: str = ""


@dataclass(frozen=True, slots=True)
class TextShape:
    """What decides a text's windows besides the text."""

    title: str = ""
    description: str = ""
    mime_type: str = ""
    name: str = ""  # the original file name, else the source_uri
    kind: str = ""  # the discussion kind: "chat", "meeting" or ""
    turns: tuple[TurnSpan, ...] = ()


@dataclass(frozen=True)
class Chunk:
    idx: int
    text: str
    section_path: tuple[str, ...] = ()
    section_depth: int = 0
    section_idx: int = 0
    char_start: int = 0
    # The context embedded before the text (`chunk_context`, cut to fit), the tokens of
    # both by the embedder's count, and the document's content class; unset ("" and 0)
    # for a chunk no window plan made.
    context: str = ""
    tokens: int = 0
    content_class: str = ""

    @property
    def breadcrumb(self) -> str:
        return SEPARATOR.join(self.section_path)

    @property
    def keys(self) -> tuple[str, ...]:
        """A text chunk has no exact lookup keys."""
        return ()

    @property
    def meta(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.section_path:
            out |= {
                "section_path": list(self.section_path),
                "section_depth": self.section_depth,
                "section_idx": self.section_idx,
                "char_start": self.char_start,
            }
        if self.content_class:
            out |= {"content_class": self.content_class, "tokens": self.tokens}
        return out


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


def fit_header(header: str, counter: TokenCounter, budget_tokens: int) -> str:
    """`header` as a window of `budget_tokens` carries it: cut with the truncation mark to
    at most HEADER_MAX_SHARE of the budget (`fit_text`), so every window has room for
    text. The cut header is the one stored and embedded."""
    if not header:
        return header
    return fit_text(header, counter, int(budget_tokens * HEADER_MAX_SHARE))[0]


def _segments(
    text: str, start: int, end: int, apart: Sequence[tuple[int, int]]
) -> list[tuple[int, str]]:
    """(offset, text) of the pieces of `text[start:end]` cut at the `apart` boundaries,
    each without its blank padding, the blank ones left out. With no `apart` span inside,
    the whole slice."""
    cuts = sorted({b for s, e in apart for b in (s, e) if start < b < end})
    if not cuts:
        return [(start, text[start:end])]
    out: list[tuple[int, str]] = []
    for a, b in zip([start, *cuts], [*cuts, end], strict=True):
        piece = text[a:b]
        lead = len(piece) - len(piece.lstrip("\n"))
        piece = piece.strip("\n")
        if piece.strip():
            out.append((a + lead, piece))
    return out


def _longest_fit(fits: Callable[[int], bool], lo: int, hi: int, guess: int) -> int:
    """The largest end in [lo, hi] a count proves to fit, `lo` taken to fit: a probe at
    `guess`, a gallop away from it, then a bisection. Counts are not monotone under
    subword merges, so the answer is an end a count proved, never one inferred from its
    neighbours; `lo` when none is."""
    k = min(max(guess, lo + 1), hi)
    if k <= lo:
        return lo
    good, bad, step = lo, hi + 1, max(1, (k - lo) // 16)
    if fits(k):
        good = k
        while good < hi:  # gallop up to the first end too long
            k = min(hi, good + step)
            if not fits(k):
                bad = k
                break
            good, step = k, step * 2
    else:
        bad = k
        while bad - good > 1:  # gallop down to the first end that fits
            k = max(good + 1, bad - step)
            if fits(k):
                good = k
                break
            bad, step = k, step * 2
    while bad - good > 1:
        mid = (good + bad) // 2
        if fits(mid):
            good = mid
        else:
            bad = mid
    return good


def _snap_back(seg: str, start: int, end: int) -> int:
    """`end` moved back to just past the best boundary within SNAP_SHARE of the window's
    length before it (`_BOUNDARIES`, in order); `end` with none."""
    lo = max(start + 1, end - int(SNAP_SHARE * (end - start)))
    for boundary in _BOUNDARIES:
        if ends := [m.end() for m in boundary.finditer(seg, lo, end)]:
            return ends[-1]
    return end


def _past_word(seg: str, start: int, limit: int, reach: int) -> int:
    """`start`, or just past the next space within `reach` of it when `start` would split
    a word; always before `limit`, the end of the window before it."""
    if start >= limit or seg[start - 1].isspace() or seg[start].isspace():
        return start
    space = _SPACE.search(seg, start, min(limit - 1, start + reach))
    return space.end() if space else start


def _plain(
    seg: str, base: int, header: str, counter: TokenCounter, budget: int, share: float
) -> list[Window]:
    """The windows of `seg`, which starts at `base` of the planned text."""

    def count(end: int) -> int:
        tokens = counted[end] = counter.count_tokens(embedding_text(header, seg[start:end]))
        return tokens

    def fits(end: int) -> bool:
        return count(end) <= budget

    head = counter.count_tokens(header) if header else 0
    out: list[Window] = []
    start, per_token, n = 0, _FIRST_CHARS_PER_TOKEN, len(seg)
    while start < n:
        counted: dict[int, int] = {}
        guess = start + int((budget - head) * per_token)
        end = _longest_fit(fits, start + 1, min(n, start + budget * MAX_CHARS_PER_TOKEN), guess)
        if end < n and (snapped := _snap_back(seg, start, end)) != end and fits(snapped):
            end = snapped
        tokens = counted[end] if end in counted else count(end)
        out.append(Window(base + start, base + end, header, tokens))
        if end >= n:
            break
        per_token = (end - start) / max(1, tokens - head)
        step = max(1, int((end - start) * share))
        start = _past_word(seg, start + step, end, int(SNAP_SHARE * (end - start)))
    return out


def window_plan(
    text: str,
    content_class: ContentClass,
    counter: TokenCounter,
    *,
    budget_tokens: int,
    stride_share: float,
    apart: Sequence[tuple[int, int]] = (),
    turns: Sequence[TurnSpan] = (),
    header: str = "",
) -> list[Window]:
    """`text` in windows of at most `budget_tokens` by `counter`, each counted with
    `header` before it (cut first to at most half a window, `fit_header`), covering the
    text with no gap. A window's next one starts `stride_share` (0.5 to 1.0) of its length
    after it, so 1.0 leaves no overlap. A passage of `apart` (sorted, disjoint spans) is
    windowed on its own. `content_class` and `turns` (a chat's or a transcript's turn
    spans) leave plain windows unchanged. ValueError for a budget under MIN_WINDOW_TOKENS
    or a share out of range."""
    if budget_tokens < MIN_WINDOW_TOKENS:
        raise ValueError(f"a window holds at least {MIN_WINDOW_TOKENS} tokens, not {budget_tokens}")
    if not 0.5 <= stride_share <= 1.0:
        raise ValueError(f"a window's stride share is from 0.5 to 1.0, not {stride_share}")
    header = fit_header(header, counter, budget_tokens)
    return [
        w
        for base, seg in _segments(text, 0, len(text), apart)
        for w in _plain(seg, base, header, counter, budget_tokens, stride_share)
    ]


def _windowed(
    chunks: list[Chunk],
    text: str,
    span: tuple[int, int],
    sec: Section | None,
    spec: WindowSpec,
    apart: Sequence[tuple[int, int]],
    turns: Sequence[TurnSpan],
) -> None:
    """Appends the chunks of `text[span]`, under section `sec` (None: no section)."""
    start, end = span
    path = sec.path if sec is not None else ()
    windows = window_plan(
        text[start:end],
        spec.content_class,
        spec.counter,
        budget_tokens=spec.budget_tokens,
        stride_share=spec.stride_share,
        apart=[(s - start, e - start) for s, e in apart if s < end and e > start],
        turns=[
            TurnSpan(max(t.char_start, start) - start, min(t.char_end, end) - start, t.speaker)
            for t in turns
            if t.char_start < end and t.char_end > start
        ],
        header=chunk_context(spec.title, spec.description, SEPARATOR.join(path)),
    )
    chunks += [
        Chunk(
            idx=len(chunks) + i,
            text=text[start + w.start : start + w.end],
            section_path=path,
            section_depth=sec.depth if sec is not None else 0,
            section_idx=sec.idx if sec is not None else 0,
            char_start=start + w.start,
            context=w.header,
            tokens=w.tokens,
            content_class=spec.content_class,
        )
        for i, w in enumerate(windows)
    ]


def chunk_document(
    content: str,
    *,
    spec: WindowSpec,
    apart: Sequence[tuple[int, int]] = (),
    turns: Sequence[TurnSpan] = (),
) -> list[Chunk]:
    """Chunk a document: split on headings, then window inside each section by `spec`.
    A document without headings is windowed over its whole text, and so is one of
    headings alone; an empty one is one empty chunk. Loom marker lines are blanked first,
    offsets kept: they are instructions, not text. `apart`: spans (sorted, apart) the
    original hid, each chunked on its own and never read for headings
    (`hidden_text.blank_ranges`): a chunk is wholly inside one or wholly outside all.
    `turns`: the text's turn spans. Chunk indices are dense and in document order."""
    text = blank_markers(content)
    shape = blank_ranges(text, apart)
    sections = detect_sections(shape)
    chunks: list[Chunk] = []
    if apart and sections and sections[0].path:
        # A preamble the original wholly hid reads blank, so the split kept no section
        # for it: the text before the first heading's line is chunked with no path.
        head = shape.rfind("\n", 0, len(shape) - len(shape.lstrip())) + 1
        sections.insert(0, Section(path=(), depth=0, start=0, end=head))
    for sec in sections:
        body = text[sec.start : min(sec.end, len(text))]
        # Strip the blank padding around a section body but keep offsets honest.
        lead = len(body) - len(body.lstrip("\n"))
        body = body.strip("\n")
        if body.strip():
            start = sec.start + lead
            _windowed(chunks, text, (start, start + len(body)), sec, spec, apart, turns)
    if not chunks:  # no headings, or headings and no body: the whole text
        _windowed(chunks, text, (0, len(text)), None, spec, apart, turns)
    if not chunks:  # empty: one empty chunk, which still carries its context
        header = fit_header(
            chunk_context(spec.title, spec.description, ""), spec.counter, spec.budget_tokens
        )
        tokens = spec.counter.count_tokens(header)
        return [Chunk(0, text, context=header, tokens=tokens, content_class=spec.content_class)]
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
    "HEADER_MAX_SHARE",
    "MIN_WINDOW_TOKENS",
    "WINDOW_MARGIN",
    "Chunk",
    "OutlineEntry",
    "TextShape",
    "TurnSpan",
    "Window",
    "WindowSpec",
    "chunk_context",
    "chunk_document",
    "embedding_text",
    "fit_header",
    "outline",
    "window_plan",
]

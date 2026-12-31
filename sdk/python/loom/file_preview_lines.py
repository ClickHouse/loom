"""Choose numbered lines within a preview's existing spans for local display."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

from loom.file_passage_terms import _tokens
from loom.file_selection import _checked_files
from loom.file_sources import _FILE_BYTES

_KINDS = ("function", "method", "class", "class_skeleton", "file_header", "other", "symbol")


def _terms(text: str) -> set[str]:
    # Count each word once, without also counting adjacent pairs.
    return {word for word, _ in _tokens(text, {}) if not word.startswith(":")}


class _Line(NamedTuple):
    size: int
    wire_size: int
    terms: set[str]


class _Excerpt(NamedTuple):
    path: str
    opening: tuple[int, ...]
    anchor: int
    lines: dict[int, _Line]
    original: set[str]

    def size(self, numbers: tuple[int, ...]) -> int:
        return sum(self.lines[n].size for n in numbers)


def _verified_opening(row: Mapping[str, Any], text: list[str]) -> list[int] | None:
    if row["end_line"] > len(text) - (text[-1] == ""):
        return None
    # _checked_files verified the wire format. Check every displayed byte
    # against this one immutable value, even for files that keep their lines.
    opening = []
    for numbered in row["body"].removesuffix("\n").split("\n"):
        label, _, shown = numbered.partition("\t")
        n = int(label)
        if text[n - 1] != shown:
            return None
        opening.append(n)
    if row["body"].endswith("\n") != (opening[-1] < len(text)):
        return None
    return opening


def _excerpt(row: Mapping[str, Any], source: str | None, asked: set[str]) -> _Excerpt | None:
    if type(source) is not str or len(source) > _FILE_BYTES or "\0" in source:
        return None
    try:
        if len(source.encode()) > _FILE_BYTES:
            return None
    except UnicodeEncodeError:
        return None
    text = source.split("\n")
    start, end = row["start_line"], row["end_line"]
    opening = _verified_opening(row, text)
    if not opening:
        return None
    anchor = next(
        (n for n in opening if text[n - 1].strip() and not text[n - 1].lstrip().startswith("@")),
        opening[0],
    )
    # A skeleton can skip whole methods between its visible lines.
    expand = row["kind"] != "class_skeleton" and end - start < 256 and text[anchor - 1].strip()
    lines = {}
    for n in range(start, end + 1) if expand else opening:
        raw = text[n - 1]
        line = raw.removesuffix("\r") if n < len(text) else raw
        if len(line) <= 144 and line.replace("\t", "").isprintable():
            # LF-separated displays count one separator per line, less one
            # per file. The wire preserves CRLF and a missing final LF.
            size = len(str(n)) + len(line.encode()) + 2
            wire_size = size + (raw != line) - (n == len(text))
            lines[n] = _Line(size, wire_size, _terms(line) & asked)
    if not set(opening) <= lines.keys():
        return None
    original = set().union(*(lines[n].terms for n in opening))
    return _Excerpt(row["path"], tuple(opening), anchor, lines, original)


def _gain(added: set[str]) -> int:
    names = sum(t.startswith("@") for t in added)
    if names or sum(t.startswith("#") for t in added) >= 2 or sum(len(t) >= 5 for t in added) >= 2:
        return len(added) + names
    return 0


class _Window(NamedTuple):
    score: int
    saving: int
    numbers: tuple[int, ...]


def _best(page: _Excerpt, seen: set[str], spare: int) -> _Window | None:
    """Keep the anchor plus one or two adjacent lines. Prefer the shorter tie."""
    best = None
    for first in page.lines:
        if first <= page.anchor:
            continue
        for numbers in ((page.anchor, first), (page.anchor, first, first + 1)):
            if len(numbers) > len(page.opening) or numbers[-1] not in page.lines:
                continue
            found = set().union(*(page.lines[n].terms for n in numbers))
            if not page.original < found or not found - seen:
                continue
            score = _gain(found - page.original)
            saving = page.size(page.opening) - page.size(numbers)
            if score and saving >= -spare and (not best or (score, saving) > best[:2]):
                best = _Window(score, saving, numbers)
    return best


def _sizes(pages: list[_Excerpt], selected: list[tuple[int, ...]]) -> tuple[int, int, int, int]:
    lines = [p.lines[n] for p, numbers in zip(pages, selected, strict=True) for n in numbers]
    # A caller splitting on LF alone keeps each CR but joins even
    # unterminated lines with a separator.
    return (
        sum(line.size for line in lines),
        sum(line.wire_size for line in lines),
        sum(max(line.size, line.wire_size) for line in lines),
        # A text reader can normalize CRLF and keep the missing final LF.
        sum(min(line.size, line.wire_size) for line in lines),
    )


def _choose(pages: list[_Excerpt]) -> tuple[tuple[str, tuple[int, ...]], ...]:
    seen = set().union(*(page.original for page in pages))
    spare = [
        (page.lines[n].size, n, i)
        for i, page in enumerate(pages)
        for n in page.opening
        if n != page.anchor and not page.lines[n].terms
    ]
    choices = []
    for i, page in enumerate(pages):
        available = sum(size for size, _, other in spare if i != other)
        if window := _best(page, seen, available):
            choices.append((window, i))
    choices.sort(reverse=True)
    if not choices or (len(choices) > 1 and choices[0][0].score == choices[1][0].score):
        return ()
    window, winner = choices[0]
    selected = [p.opening for p in pages]
    budget = _sizes(pages, selected)
    selected[winner] = window.numbers

    def fits() -> bool:
        return all(
            used <= limit for used, limit in zip(_sizes(pages, selected), budget, strict=True)
        )

    # A longer window may borrow one uninformative line from another
    # opening only if that path still has at least two lines.
    for _, n, other in sorted(spare, reverse=True):
        if fits():
            break
        if winner != other and len(selected[other]) > 2:
            selected[other] = tuple(line for line in selected[other] if line != n)
    if not fits():
        return ()
    return tuple((p.path, numbers) for p, numbers in zip(pages, selected, strict=True))


def _display_files(
    namespace: str,
    preview: Mapping[str, Any],
    commit: str,
    *,
    org: str = "",
    test_hits: bool = False,
) -> dict[str, str]:
    """Validate the preview and scope before asking for caller-owned text."""
    if (
        type(commit) is not str
        or commit == "0" * 40
        or preview.get("ambiguous")
        or preview.get("partial_reason")
        or preview.get("abstain_code")
        or preview.get("next_cursor")
        or preview.get("has_more")
    ):
        return {}
    files = _checked_files(namespace, preview, test_hits=test_hits)
    if not files or preview["as_of"]["commit"] != commit:
        return {}
    rows = preview["results"]
    if any(
        item.get("org") not in (None, "", org) or item.get("namespace") not in (None, "", namespace)
        for item in (preview, preview["as_of"], *rows)
    ):
        return {}
    if any(
        r.get("kind") not in _KINDS or r.get("tier") == "overlay"
        for r in rows
        if r["path"] in files
    ):
        return {}
    return files


def suggest(
    query: str,
    namespace: str,
    preview: Mapping[str, Any],
    sources: Mapping[str, str],
    commit: str,
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    if (
        type(query) is not str
        or not 0 < len(query) <= 256
        or not query.isprintable()
        or not isinstance(sources, Mapping)
    ):
        return ()
    files = _display_files(namespace, preview, commit)
    if not files:
        return ()
    rows = preview["results"]
    # Capture all extents before consulting a caller-supplied mapping.
    visible = [dict(row) for row in rows if row["path"] in files]
    asked = _terms(query)
    if not asked:
        return ()
    pages = []
    for row in visible:
        page = _excerpt(row, sources.get(row["path"]), asked)
        if not page:
            return ()
        pages.append(page)
    return _choose(pages)

"""The citations a draft holds, found by their shape: the citation markers an assistant
answer writes (`server.assistant.domain.citations`), each with its optional quote, and
every bare http(s) link outside them. Offsets count Python string characters (code
points), not UTF-16 units. Pure: `server.knowledge.app.draft_citations` checks them."""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Literal

from server.assistant.domain.citations import Citation, parse_spans

TextKind = Literal["doc", "memory", "live", "link", "help", "code", "sql"]

# Marks of prose that no link holds: typographic quotes, and the full-width punctuation
# and brackets of CJK text, which may follow a link with no space between.
_PROSE_MARKS = "“”‘’«»。、，：；！？（）「」『』【】"
# A bare link runs to the first space, quote, bracket, parenthesis, backtick, character
# no URI holds (RFC 3986) or mark of `_PROSE_MARKS`, so a Markdown link's target, an
# autolink's `<...>` and a code span end where the link does, and takes at most
# `_LINK_CHARS` characters after its scheme.
_LINK_CHARS = 2048
_LINK = re.compile(rf"https?://[^\s<>\"'`{{}}|\\^\[\](){_PROSE_MARKS}]{{1,{_LINK_CHARS}}}")
# The longest `ref` a draft yields: a link's; a marker's address or path runs to 2,048
# characters at most (`server.assistant.domain.citations`).
MAX_REF_CHARS = len("https://") + _LINK_CHARS
# Punctuation that ends the sentence a link stands in, and the Markdown emphasis marks
# around it, not the link.
_TRAILING = ".,;:!?*_~"


@dataclass(frozen=True)
class DraftCitation:
    """One citation of a draft and its `[start, end)` there. `ref` is what it names: the
    document's address, the memory key, the live receipt digest, the link, or the help or
    code path; empty for a sql block."""

    kind: TextKind
    start: int
    end: int
    ref: str
    section: tuple[str, ...] = ()
    # The revision a doc citation names, in decimal; empty when it names none.
    revision: str = ""
    # The version a memory citation names, in decimal.
    version: str = ""
    quote: str = ""


def _of_marker(start: int, end: int, c: Citation) -> DraftCitation:
    return DraftCitation(
        kind=c.kind,
        start=start,
        end=end,
        ref=c.digest if c.kind == "live" else c.ref,
        section=c.section,
        revision=c.revision,
        version=c.version,
        quote=c.quote,
    )


def _merged(spans: list[tuple[int, int]]) -> tuple[list[int], list[int]]:
    """The starts and ends of the disjoint runs `spans` cover (a sql block can hold a
    marker), in order."""
    starts: list[int] = []
    ends: list[int] = []
    for start, end in sorted(spans):
        if ends and start < ends[-1]:
            ends[-1] = max(ends[-1], end)
        else:
            starts.append(start)
            ends.append(end)
    return starts, ends


def extract(text: str) -> list[DraftCitation]:
    """Every citation of `text` in text order: each marker, repeats kept, and each link
    outside every marker, its trailing punctuation trimmed unless it runs into `(`, the
    first of each value kept."""
    found = [_of_marker(start, end, c) for start, end, c in parse_spans(text)]
    starts, ends = _merged([(c.start, c.end) for c in found])
    seen: set[str] = set()
    for m in _LINK.finditer(text):
        run = bisect.bisect_right(starts, m.start()) - 1
        if run >= 0 and m.start() < ends[run]:
            continue
        # A link that runs into `(` is cut inside its path, as `.../Retention_(policy)` is:
        # kept as written, so it names no shorter address than the one it was cut to.
        link = m[0] if text.startswith("(", m.end()) else m[0].rstrip(_TRAILING)
        if link in seen or not link.partition("://")[2]:
            continue
        seen.add(link)
        found.append(DraftCitation("link", m.start(), m.start() + len(link), link))
    return sorted(found, key=lambda c: c.start)

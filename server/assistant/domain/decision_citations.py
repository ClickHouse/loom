"""The decision a verified memory citation names: where it came from, the speaker, time
and offset of its quote, the link that opens the quote, its source's title, and the one
line every client shows for it. Read off the decision rows and search hits the citation
matched; a field those reads lack is '' or null, never a guess. Pure: no I/O."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.assistant.domain.read_values import as_iso, as_mapping, as_text
from server.core.invisible_chars import INVISIBLE
from server.knowledge.domain.discussion import clock_text
from server.knowledge.domain.source_fields import display_link
from server.memory.domain.lineage import ORIGINS

NAME_CHARS: Final = 80  # not a setting: the longest name the line shows
_MONTHS: Final = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
# The zero width non-joiner and joiner, which a script's words and an emoji sequence need
# and which reorder no text: `_one_line` keeps them.
_JOINERS: Final = frozenset("\u200c\u200d")
# The combining marks. One that sits on no character shows as a spacing accent, and NFKC
# writes a spacing accent, such as the double acute accent, as a space and a combining mark.
_MARKS: Final = frozenset({"Mn", "Me"})
# Each mark Unicode names a single quotation mark, prime, apostrophe, turned or reversed
# comma, half ring, geresh, saltillo, vertical line, or acute or grave accent. Two or more
# in a row read as one double quote, and NFKC writes a double prime as two primes; one
# alone stays, as in O'Brien.
_SINGLE_MARKS: Final = frozenset(
    "'`\u02b9\u02bb\u02bc\u02bd\u02be\u02bf\u02c8\u02ca\u02cb\u02ce\u02cf\u02f4\u055a\u05f3"
    "\u07f4\u07f5\u2018\u2019\u201a\u201b\u2032\u2035\u2039\u203a\u275b\u275c\u275f\ua78b\ua78c"
)
# What the line turns into a space in a name folded to NFKC, so the name cannot close the
# quotes around it or open its own: `"`; each mark Unicode names a double quotation mark,
# double prime, double apostrophe, middle double grave or acute accent, ditto mark or
# gershayim; and a run of two or more single marks (`_SINGLE_MARKS`).
_DOUBLE_QUOTES: Final = re.compile(
    '["\u00ab\u00bb\u02ba\u02ee\u02f5\u02f6\u05f4\u201c-\u201f\u275d\u275e\u2760\u2e42\u3003'
    "\u301d-\u301f\U0001f676-\U0001f678]"
    f"|[{re.escape(''.join(sorted(_SINGLE_MARKS)))}]{{2,}}"
)


class CitedDecision(NamedTuple):
    """A memory citation's decision: `CitationDecision`'s fields, its line included, the
    link that opens its quote and the title of the source its quote is from."""

    fields: dict[str, Any]
    link: str
    title: str


def decision_fields(reads: Sequence[Mapping[str, Any]]) -> CitedDecision | None:
    """The decision a memory citation names, off `reads`, the items that hold its version
    in the order the answer read them; None when none names a known `origin`. Its fields
    and link come from the decision whose quote is fullest (`_quote_rank`, the first of
    equals), its title from the first quote that names its source's, which only a
    `search.query` hit serves. A field of the wrong shape reads as absent."""
    decisions = [read for read in reads if read.get("origin") in ORIGINS]
    if not decisions:
        return None
    node = max(decisions, key=_quote_rank)
    quote = as_mapping(node.get("quote"))
    offset = _ms(quote.get("offset_start_ms"))
    recording = _recording_file(quote)
    fields = {
        "origin": node["origin"],
        "speaker": _one_line(quote.get("speaker")),
        # When the quoted words were said, else the row's `valid_at`: when the decision was
        # made, for one mined from a meeting or a chat when its outcome was said.
        "said_at": as_iso(quote.get("said_at")) or as_iso(node.get("valid_at")),
        "offset_ms": offset,
        "recording_file": recording,
        "version": _version(node),
    }
    link = link_at(
        display_link(as_text(quote.get("link"))) or "",
        offset if _plays_from_offset(quote, recording) else None,
    )
    quotes = (as_mapping(read.get("quote")) for read in decisions)
    title = next((t for q in quotes if (t := as_text(q.get("source_title")))), "")
    return CitedDecision({**fields, "line": citation_line(fields)}, link, title)


def link_at(link: str, offset_ms: int | None) -> str:
    """`link` opening `offset_ms` into what it plays: a media fragment `#t=<whole seconds>`
    appended when an offset is known and the link has no fragment of its own; `link`
    unchanged otherwise."""
    if not link or offset_ms is None or "#" in link:
        return link
    return f"{link}#t={offset_ms // 1000}"


def said_date(iso: str) -> str:
    """'4 Mar 2026', the UTC day of an ISO 8601 time; '' for '' or a value that is no
    time."""
    at = as_iso(iso)
    if not at:
        return ""
    day = datetime.fromisoformat(at)
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def citation_line(d: Mapping[str, Any]) -> str:
    """The one line every client shows for a decision citation, built from its fields:
    `Decision, meeting, said by "Ana Diaz" on 4 Mar 2026 (at 12:34)`. A part with no value
    is left out with its words. The speaker shows as the source labels them, in double
    quotes, since no read says which person a name is, and as `_unquoted` gives it."""
    speaker, day = _unquoted(d["speaker"]), said_date(d["said_at"])
    said = " ".join(
        part
        for part in (
            f'said by "{speaker}"' if speaker else "",
            f"on {day}" if day else "",
            _at(d["offset_ms"], d["recording_file"]),
        )
        if part
    )
    head = f"Decision, {d['origin']}"
    return f"{head}, {said}" if said else head


def _quote_rank(decision: Mapping[str, Any]) -> int:
    """How fully `decision` serves its quote: 2 for a quote that states how precisely its
    time is known (`memory.get`'s, whose link can open at its offset), 1 for one that does
    not (a `search.query` hit's), 0 for none (a `memory.search` hit)."""
    quote = decision.get("quote")
    if not isinstance(quote, Mapping):
        return 0
    return 2 if "time_precision" in quote else 1


def _plays_from_offset(quote: Mapping[str, Any], recording_file: int) -> bool:
    """Whether the quote's offset is a position in what its link plays: a link the read
    names a recording (never a transcript, a chat message or a link of no stated kind),
    a turn whose start the read says is known (never a quote of no stated precision),
    and a meeting recorded as one file, whose single link plays the timeline the offset
    counts on."""
    return (
        quote.get("link_kind") == "recording"
        and quote.get("time_precision") == "turn"
        and not recording_file
    )


def _recording_file(quote: Mapping[str, Any]) -> int:
    """The recording file the quote's offset counts from (1-based) when its meeting was
    recorded in several files; 0 for one file or none."""
    file, files = _count(quote.get("recording_file")), _count(quote.get("recording_files"))
    return file if file >= 2 or (file and files >= 2) else 0


def _at(offset_ms: int | None, recording_file: int) -> str:
    if offset_ms is None:
        return ""
    where = f" in recording {recording_file}" if recording_file else ""
    return f"(at {clock_text(offset_ms)}{where})"


def _one_line(value: object) -> str:
    """`value` on one line, so text from a source cannot break the line: each character
    Python does not print (a control, format, separator, surrogate, private-use or
    unassigned one), except a joiner (`_JOINERS`), becomes a space, and white space is
    collapsed; '' for anything that is not text."""
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if c.isprintable() or c in _JOINERS else " " for c in value).split())


def _unquoted(name: str) -> str:
    """`name` as the line shows it: folded to NFKC, which makes a full width `"` ASCII;
    without the marks and the characters drawn as nothing that follow a single mark
    (`_bare_singles`); each look-alike of a double quote a space (`_DOUBLE_QUOTES`), then
    each blank and each combining mark on no character a space (`_unmarked`); white space
    collapsed; and cut (`_shown`)."""
    folded = _bare_singles(unicodedata.normalize("NFKC", name))
    return _shown(" ".join(_unmarked(_DOUBLE_QUOTES.sub(" ", folded)).split()))


def _bare_singles(text: str) -> str:
    """`text` without each combining mark (`_MARKS`) or character drawn as nothing
    (`invisible_chars.INVISIBLE`: a joiner or a Hangul filler among them) that follows a
    single mark (`_SINGLE_MARKS`), with only other such characters between: drawn on the
    mark or not drawn at all, it would keep apart two marks that read as one double
    quote."""
    chars: list[str] = []
    after_single = False
    for c in text:
        if after_single and (unicodedata.category(c) in _MARKS or INVISIBLE.match(c)):
            continue
        after_single = c in _SINGLE_MARKS
        chars.append(c)
    return "".join(chars)


def _unmarked(text: str) -> str:
    """`text` with a space for each blank, a character drawn as nothing that is no joiner or
    combining mark (`invisible_chars.INVISIBLE`: a Hangul filler), and for each combining
    mark (`_MARKS`) that opens `text` or follows white space or a blank, with only joiners
    or other such marks between: a mark there sits on no letter and shows as a spacing
    accent, which can read as a quote."""
    chars, bare = list(text), True
    for i, c in enumerate(chars):
        if unicodedata.category(c) in _MARKS:
            if bare:
                chars[i] = " "
        elif c not in _JOINERS:
            if INVISIBLE.match(c):
                chars[i] = " "
            bare = chars[i].isspace()
    return "".join(chars)


def _shown(text: str) -> str:
    """`text` cut to NAME_CHARS with an ellipsis."""
    return text if len(text) <= NAME_CHARS else text[: NAME_CHARS - 1].rstrip() + "…"


def _version(row: Mapping[str, Any]) -> str:
    """The memory version the row is, as a decimal string above 0; '' when it names none.
    Read as the citation matched it: `version_text`, which a `memory.get` projected to it
    serves alone, else `version`."""
    for value in (row.get("version_text"), row.get("version")):
        text = str(value) if type(value) in (int, str) else ""
        if text.isascii() and text.isdecimal() and text.lstrip("0"):
            return text
    return ""


def _ms(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _count(value: object) -> int:
    return value if type(value) is int and value > 0 else 0


__all__ = [
    "NAME_CHARS",
    "CitedDecision",
    "citation_line",
    "decision_fields",
    "link_at",
    "said_date",
]

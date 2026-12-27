"""The decision a verified memory citation names: where it came from, its source's title,
the speaker, time and offset of its quote, the link that opens the quote, who decided it
and who owns it, whether the version is current or superseded, and the one line every
client shows for it. Read off the decision rows, search hits and history versions the
citation matched; a field those reads lack is '', null or false, never a guess. Pure: no
I/O."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.assistant.domain.read_values import as_count, as_iso, as_mapping, as_text
from server.core.evidence import clean_datetime
from server.core.invisible_chars import INVISIBLE
from server.knowledge.domain.discussion import clock_text
from server.knowledge.domain.source_fields import display_link
from server.memory.domain.decision_schema import BASES
from server.memory.domain.lineage import AUTHOR_STANCES, ORIGINS

NAME_CHARS: Final = 80  # not a setting: the longest name or title the line shows
# The bases of a person no one confirmed: a source's own field named them, or a writer
# sent them with no support. The line marks such a person unconfirmed.
LEAD_BASES: Final = frozenset({"field", "asserted"})
# The people a decision row names, each with the words that open its part of the line.
_PEOPLE: Final = (("decision_maker", "decided by"), ("owner", "owner"))
# The states a `memory.history` read gives a decision's version, by the flag it sets.
_STATES: Final = ("current", "superseded")
# The key of a history version's state in the read `history_version` builds, which no op
# serves, so it also marks that read.
_STATE_KEY: Final = "version_state"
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
# What the line turns into a space in a name or title folded to NFKC, so it cannot close
# the quotes around a name or open its own: `"`; each mark Unicode names a double
# quotation mark, double prime, double apostrophe, middle double grave or acute accent,
# ditto mark or gershayim; and a run of two or more single marks (`_SINGLE_MARKS`).
_DOUBLE_QUOTES: Final = re.compile(
    '["\u00ab\u00bb\u02ba\u02ee\u02f5\u02f6\u05f4\u201c-\u201f\u275d\u275e\u2760\u2e42\u3003'
    "\u301d-\u301f\U0001f676-\U0001f678]"
    f"|[{re.escape(''.join(sorted(_SINGLE_MARKS)))}]{{2,}}"
)
# What the line turns into a space in a name or title folded to NFKC, so it cannot open a
# part of its own, such as `; decided by`: `;` (NFKC writes the Greek question mark and the
# small, full width and vertical semicolons as `;`) and each mark Unicode names a semicolon.
_SEMICOLONS: Final = str.maketrans(
    dict.fromkeys(";\u061b\u1364\u204f\u236e\u2e35\ua6f6\U0001da89", " ")
)


class CitedDecision(NamedTuple):
    """A memory citation's decision: `CitationDecision`'s fields, its line included, and
    the link that opens its quote."""

    fields: dict[str, Any]
    link: str


def decision_fields(reads: Sequence[Mapping[str, Any]]) -> CitedDecision | None:
    """The decision a memory citation names, off `reads`, the items that hold its version
    in the order the answer read them, a `memory.history` row as `history_version` gives
    it; None when none names a known `origin`. Its quote's fields and link come from the
    decision whose quote is fullest (`_quote_rank`, the first of equals), its source title
    from that quote's source (`_source_title`), its said time from the quote, else from
    the reads (`_said_at`), each person field by field off the reads that name them
    (`_people`), which a history version never does, its version from the first read that
    names one, as every read holds it, and its state from the first history version, the
    one read that states it. A field of the wrong shape reads as absent."""
    decisions = [read for read in reads if read.get("origin") in ORIGINS]
    if not decisions:
        return None
    node = max(decisions, key=_quote_rank)
    quote = as_mapping(node.get("quote"))
    offset = _ms(quote.get("offset_start_ms"))
    recording = _recording_file(quote)
    fields = {
        "origin": node["origin"],
        "source_title": _source_title(quote, decisions),
        "speaker": _one_line(quote.get("speaker")),
        "said_at": _said_at(quote, node, decisions),
        "offset_ms": offset,
        "recording_file": recording,
        **_people(decisions),
        "version": next(filter(None, map(_version, reads)), ""),
        "state": next((st for r in decisions if (st := r.get(_STATE_KEY)) in _STATES), ""),
    }
    link = link_at(
        display_link(as_text(quote.get("link"))) or "",
        offset if _plays_from_offset(quote, recording) else None,
    )
    return CitedDecision({**fields, "line": citation_line(fields)}, link)


def history_version(row: Mapping[str, Any], versions: object) -> dict[str, Any] | None:
    """The decision read a `memory.history` row is, for `decision_fields`: the version of
    `versions`, that read's `decision_versions`, whose `memory_versions` lists the row's
    version; None when none does. Its quote is the source of the version's `lineage`, of a
    known origin, that said it (`_source_rank`), and its origin that source's, `recorded`
    with none. Its `valid_at` is when the version was said. It names no people: a version
    serves none, and the row's `value` is the decision's statement. Its state is the
    version's flag, '' with neither set."""
    cited = _version(row)
    found = (
        next(
            (v for v in map(as_mapping, versions) if cited in _texts(v.get("memory_versions"))),
            None,
        )
        if cited and isinstance(versions, list)
        else None
    )
    if found is None:
        return None
    lineage = found.get("lineage")
    known = [
        s
        for s in map(as_mapping, lineage if isinstance(lineage, list) else ())
        if s.get("origin") in ORIGINS
    ]
    source = max(known, key=_source_rank, default=None)
    return {
        "origin": source["origin"] if source else "recorded",
        "quote": None
        if source is None
        else {
            "source_title": source.get("source_title"),
            "speaker": source.get("speaker"),
            "said_at": source.get("said_at"),
            "offset_start_ms": source.get("offset_ms"),
            "link": source.get("link"),
        },
        "valid_at": found.get("said_at"),
        "version_text": cited,
        _STATE_KEY: next((st for st in _STATES if found.get(st) is True), ""),
    }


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
    day = clean_datetime(iso)
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}" if day is not None else ""


def citation_line(d: Mapping[str, Any]) -> str:
    """The one line every client shows for a decision citation, built from its fields:
    `Decision, meeting: "Weekly planning", said by "Ana Diaz" on 4 Mar 2026 (at 12:34);
    decided by Ana Diaz; owner "Bo Chen" (unconfirmed)`. A part with no value is left out
    with its words. The source title and each name show as `_unquoted` gives them. The
    source title and the speaker show as the source wrote them, in double quotes, so no
    word of a title reads as a part of the line and no read is taken to say which person
    a speaker is; a decision maker or owner shows in double quotes unless it resolved to
    a person, marked unconfirmed when its basis is a lead (`LEAD_BASES`)."""
    title, speaker = _unquoted(d["source_title"]), _unquoted(d["speaker"])
    day = said_date(d["said_at"])
    said = " ".join(
        part
        for part in (
            f'said by "{speaker}"' if speaker else "",
            f"on {day}" if day else "",
            _at(d["offset_ms"], d["recording_file"]),
        )
        if part
    )
    head = f'Decision, {d["origin"]}: "{title}"' if title else f"Decision, {d['origin']}"
    line = f"{head}, {said}" if said else head
    return line + "".join(_person(d, role, words) for role, words in _PEOPLE)


def _source_rank(source: Mapping[str, Any]) -> tuple[bool, bool, bool, float]:
    """A lineage source's rank as the quote of its version, the highest cited (the first of
    equals): one that stated the version (`AUTHOR_STANCES`) above one that said it again,
    which may have been said after a later version was, then one the reader can open
    (`_opens`) above one they cannot, then the later said, one with no said time below any
    with one."""
    said = clean_datetime(source.get("said_at"))
    authored = source.get("stance") in AUTHOR_STANCES
    return authored, _opens(source), said is not None, said.timestamp() if said else 0.0


def _opens(source: Mapping[str, Any]) -> bool:
    """Whether the reader can open `source`: the history blanks the address and link, with
    the title, of a document the reader cannot read."""
    return bool(as_text(source.get("address")) or as_text(source.get("link")))


def _said_at(
    quote: Mapping[str, Any], node: Mapping[str, Any], decisions: Sequence[Mapping[str, Any]]
) -> str:
    """When the quoted words were said, else the first `valid_at` of a history version
    (when the version was said, `history_version`), of `node`, then of the other reads of
    `decisions` (when the decision was made, for one mined from a meeting or a chat when
    its outcome was said); '' when none names a time."""
    versions = (read for read in decisions if _STATE_KEY in read)
    dated = (as_iso(read.get("valid_at")) for read in (*versions, node, *decisions))
    return as_iso(quote.get("said_at")) or next(filter(None, dated), "")


def _source_title(quote: Mapping[str, Any], decisions: Sequence[Mapping[str, Any]]) -> str:
    """The title of the source `quote` is from, as the first quote of `decisions` from that
    source (by speaker and said time), `quote` among them, names it; '' when none does. A
    `memory.get` quote names none, and a quote from another source, such as a history
    version's restatement, never gives one. A quote that names neither a speaker nor a
    said time says nothing of its source, so only its own title counts."""
    source = _source_of(quote)
    if source == ("", ""):
        return _one_line(quote.get("source_title"))
    quotes = (as_mapping(read.get("quote")) for read in decisions)
    return next(
        (t for q in quotes if _source_of(q) == source and (t := _one_line(q.get("source_title")))),
        "",
    )


def _source_of(quote: Mapping[str, Any]) -> tuple[str, str]:
    return _one_line(quote.get("speaker")), as_iso(quote.get("said_at"))


def _texts(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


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
    recorded in several files; 0 for one file or none, for the first file of a quote that
    names no file count, as a `search.query` hit's does: file 1 alone does not say the
    meeting had several; and for a history version's source, which names no file."""
    file, files = as_count(quote.get("recording_file")), as_count(quote.get("recording_files"))
    return file if file >= 2 or (file and files >= 2) else 0


def _people(decisions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The decision maker and owner, each read field by field off the reads of `decisions`
    that name them, which all hold the cited version: the name from the first, the basis
    from the first that serves one, which a `memory.get` projected to some fields leaves
    out, and whether it resolved to a person the reader can read from whether any names
    the reader's address of them (`*_address`), which a `memory.get` row or a
    `memory.chain` seed's decision record serves; '', None and False for one none names."""
    fields: dict[str, Any] = {}
    for role, _ in _PEOPLE:
        named = [(name, read) for read in decisions if (name := _one_line(read.get(role)))]
        bases = (basis for _, read in named if (basis := read.get(f"{role}_basis")) in BASES)
        fields |= {
            role: named[0][0] if named else "",
            f"{role}_basis": next(bases, None),
            f"{role}_resolved": any(as_text(read.get(f"{role}_address")) for _, read in named),
        }
    return fields


def _person(d: Mapping[str, Any], role: str, words: str) -> str:
    """`role`'s part of the line: `; owner "Bo Chen" (unconfirmed)`; '' with no name."""
    name = _unquoted(d[role])
    if not name:
        return ""
    shown = name if d[f"{role}_resolved"] else f'"{name}"'
    lead = " (unconfirmed)" if d[f"{role}_basis"] in LEAD_BASES else ""
    return f"; {words} {shown}{lead}"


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


def _unquoted(text: str) -> str:
    """`text`, a name or a source title, as the line shows it, so it cannot close the
    quotes around it, open its own or open a part of the line with a semicolon: folded to
    NFKC, which makes a full width `"` ASCII; without the marks and the characters drawn
    as nothing that follow a single mark (`_bare_singles`); each semicolon (`_SEMICOLONS`)
    and each look-alike of a double quote (`_DOUBLE_QUOTES`) a space, then each blank and
    each combining mark on no character a space (`_unmarked`); white space collapsed; and
    cut (`_shown`)."""
    folded = _bare_singles(unicodedata.normalize("NFKC", text)).translate(_SEMICOLONS)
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


__all__ = [
    "LEAD_BASES",
    "NAME_CHARS",
    "CitedDecision",
    "citation_line",
    "decision_fields",
    "history_version",
    "link_at",
    "said_date",
]

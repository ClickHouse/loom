"""The decision a verified memory citation names: where it came from, its source's title,
the speaker, time and offset of its quote, the link that opens the quote, who decided it
and who owns it, whether its version is current, and the one line every client shows for
it. Read off the decision rows, search hits and decision versions the citation matched; a
field those reads lack is '', null or false, never a guess. Pure: no I/O."""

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
from server.memory.domain.lineage import ORIGINS

NAME_CHARS: Final = 80  # not a setting: the longest name or title the line shows
# The bases of a person no one confirmed: a source's own field named them, or a writer
# sent them with no support. The line marks such a person unconfirmed.
LEAD_BASES: Final = frozenset({"field", "asserted"})
# The people a decision row names, each with the words that open its part of the line.
_PEOPLE: Final = (("decision_maker", "decided by"), ("owner", "owner"))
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


def decision_fields(
    reads: Sequence[Mapping[str, Any]], decision_versions: Sequence[object] = ()
) -> CitedDecision | None:
    """The decision a memory citation names, off `reads`, the items that hold its memory
    version in the order the answer read them, and `decision_versions`, the decision
    versions their `memory.history` reads served (`DecisionVersionOut`); None when neither
    a read nor a source of its decision version names a known `origin`. A `memory.history`
    row names no origin: it is a decision through the decision version that holds its
    memory version (`_holding`), which gives the citation its state. The quote is a source
    of that decision version (`_quoted_source`), else the quote of the decision whose quote
    is fullest (`_quote_rank`, the first of equals). The origin and source title are that
    source's, else the decision's origin and the first quote's title, which only a
    `search.query` hit serves; and each person comes from the read that names them most
    fully (`_named`). A field of the wrong shape reads as absent."""
    decisions = [read for read in reads if read.get("origin") in ORIGINS]
    node: Mapping[str, Any] = max(decisions, key=_quote_rank, default={})
    memory_version = next(filter(None, map(_version, reads)), "")
    decision_version = _holding(decision_versions, memory_version)
    row_quote = as_mapping(node.get("quote"))
    source = _quoted_source(decision_version, quoted=bool(row_quote))
    quote = source or row_quote
    origin = source["origin"] if source else node.get("origin")
    if origin not in ORIGINS:
        return None
    offset = _ms(quote.get("offset_start_ms"))
    recording = _recording_file(quote)
    titles = (_one_line(as_mapping(read.get("quote")).get("source_title")) for read in decisions)
    title = _one_line(source.get("source_title")) if source else next(filter(None, titles), "")
    fields = {
        "origin": origin,
        "source_title": title,
        "speaker": _one_line(quote.get("speaker")),
        # When the quoted words were said, else when the decision version was, else the
        # row's `valid_at`: when the decision was made, for one mined from a meeting or a
        # chat when its outcome was said.
        "said_at": (
            as_iso(quote.get("said_at"))
            or as_iso(decision_version.get("said_at"))
            or as_iso(node.get("valid_at"))
        ),
        "offset_ms": offset,
        "recording_file": recording,
        **_people(decisions),
        "version": memory_version,
        "state": _state(decision_version),
    }
    link = link_at(
        display_link(as_text(quote.get("link"))) or "",
        offset if _plays_from_offset(quote, recording) else None,
    )
    return CitedDecision({**fields, "line": citation_line(fields)}, link)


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


def _quote_rank(decision: Mapping[str, Any]) -> int:
    """How fully `decision` serves its quote: 2 for a quote that states how precisely its
    time is known (`memory.get`'s, whose link can open at its offset), 1 for one that does
    not (a `search.query` hit's), 0 for none (a `memory.search` hit)."""
    quote = decision.get("quote")
    if not isinstance(quote, Mapping):
        return 0
    return 2 if "time_precision" in quote else 1


def _holding(decision_versions: Sequence[object], memory_version: str) -> Mapping[str, Any]:
    """The first of `decision_versions` whose `memory_versions` names `memory_version`; {}
    for none, and for no `memory_version`."""
    if not memory_version:
        return {}
    for decision_version in map(as_mapping, decision_versions):
        held = decision_version.get("memory_versions")
        if isinstance(held, list) and memory_version in held:
            return decision_version
    return {}


def _quoted_source(decision_version: Mapping[str, Any], *, quoted: bool) -> Mapping[str, Any]:
    """The source of `decision_version` the citation quotes, in a quote's shape (its
    `offset_ms` as `offset_start_ms`): of its `lineage` sources of a known origin, the one
    said last that the reader can open, else, when no row `quoted` the decision, the one
    said last (`_source_order`); {} for none. Its link opens at its offset only as a
    quote's does (`_plays_from_offset`)."""
    lineage = decision_version.get("lineage")
    sources = (
        [s for s in lineage if isinstance(s, Mapping) and s.get("origin") in ORIGINS]
        if isinstance(lineage, list)
        else []
    )
    latest = max(reversed(sources), key=_source_order, default=None)
    if latest is None or (quoted and not _opens(latest)):
        return {}
    return {**latest, "offset_start_ms": latest.get("offset_ms")}


def _source_order(source: Mapping[str, Any]) -> tuple[bool, bool, float]:
    """Where `source` sorts as a citation's quote: one the reader can open (`_opens`)
    ahead of one they cannot, then one whose `said_at` is a time ahead of one whose is
    not, then the later said. Of equals, `_quoted_source` takes the last listed."""
    said = clean_datetime(source.get("said_at"))
    return (_opens(source), said is not None, said.timestamp() if said is not None else 0.0)


def _opens(source: Mapping[str, Any]) -> bool:
    """Whether the reader can open `source`: the history blanks the address and link, with
    the title, of a document the reader cannot read."""
    return bool(as_text(source.get("address")) or as_text(source.get("link")))


def _state(decision_version: Mapping[str, Any]) -> str:
    """`current` for the decision version the decision serves now, `superseded` for one a
    later version replaced; '' for neither, and for no decision version."""
    if decision_version.get("current") is True:
        return "current"
    return "superseded" if decision_version.get("superseded") is True else ""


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
    meeting had several; and for a `memory.history` source, which names no file."""
    file, files = as_count(quote.get("recording_file")), as_count(quote.get("recording_files"))
    return file if file >= 2 or (file and files >= 2) else 0


def _people(decisions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The decision maker and owner, each as the read of `decisions` that names them most
    fully gives them (`_named`), with its basis and whether it resolved to a person the
    reader can read (the read names its `*_address`); '', None and False for one none
    names."""
    fields: dict[str, Any] = {}
    for role, _ in _PEOPLE:
        name, row = _named(decisions, role)
        basis = row.get(f"{role}_basis")
        fields |= {
            role: name,
            f"{role}_basis": basis if basis in BASES else None,
            f"{role}_resolved": bool(as_text(row.get(f"{role}_address"))),
        }
    return fields


def _named(decisions: Sequence[Mapping[str, Any]], role: str) -> tuple[str, Mapping[str, Any]]:
    """The person `role` names and the read that names them most fully: of the reads that
    name them, the first with the reader's address of them, which only a `memory.get` row
    serves, else the first with their basis, which a `memory.get` projected to some fields
    leaves out, else the first; ('', {}) when none names one."""
    named = [(n, r) for r in decisions if (n := _one_line(r.get(role)))]

    def served(person: tuple[str, Mapping[str, Any]]) -> tuple[bool, bool]:
        row = person[1]
        return bool(as_text(row.get(f"{role}_address"))), row.get(f"{role}_basis") in BASES

    nobody: tuple[str, Mapping[str, Any]] = ("", {})
    return max(named, key=served, default=nobody)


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
    "link_at",
    "said_date",
]

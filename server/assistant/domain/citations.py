"""The citations an assistant answer writes, as its instructions ask for them:
`[memory:<key>@v<version>]`, `[doc:<source_uri> § <section>]` (the section optional),
`[help:<docs path> § <section>]` (a page of Loom's documentation, the section optional),
`[code:<path>:<line>]`, `[live:<12 to 64 hex>]` (the start of a `live.query` call's
receipt digest, as its `cite` marker gives it), and each fenced `sql` block, which holds a
statement exactly as `insights.query` ran it. A memory, doc or live citation may end with
`| "<quote>"`, words copied from what the answer read. Pure: the checks against Loom are
in the app layer."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final, Literal

# The longest quote a marker parses: a longer one is no quote. A quote verifies only within
# the narrower folded bounds in `quotes`, so one past them is reported, not ignored.
QUOTE_PARSE_CHARS: Final = 2000
# A marker never spans lines: its parts are apart by spaces or tabs alone, and no part holds
# a line break. A quote, a document's source and section, and a help or code path hold no
# square bracket either, so none of them runs into the start of another marker.
_GAP = r"[ \t]*"
# Every repeat in a bracket marker but a gap is bounded, and a source or section ends on a
# character no gap takes, so a run of unterminated markers or of blanks is cheap to reject.
_QUOTE = rf'(?:{_GAP}\|{_GAP}"(?P<quote>[^"\[\]\n]{{1,{QUOTE_PARSE_CHARS}}})")?'
_SECTION = rf"(?:{_GAP}§{_GAP}(?P<section>[^\[\]\n]{{0,511}}?[^\[\]\s]))?"
# A key may hold `@` (an email): it runs to the last `@v<version>` before the quote or `]`.
_MEMORY = re.compile(
    r"\[memory:(?P<key>[^\]\s]{1,1024})@v(?P<version>\d{1,20})" + _QUOTE + _GAP + r"\]"
)
# An optional `, revision <n>` note follows the section; any other comma is the section's.
_DOC = re.compile(
    r"\[doc:(?P<uri>[^\[\]§\n]{0,2047}?[^\[\]§\s])"
    + _SECTION
    + rf"(?:{_GAP},{_GAP}revision[ \t]+(?P<revision>\d{{1,20}}))?"
    + _QUOTE
    + _GAP
    + r"\]"
)
_HELP = re.compile(r"\[help:(?P<path>[^\[\]§\s]{1,512}?)" + _SECTION + _GAP + r"\]")
_CODE = re.compile(r"\[code:(?P<path>[^\[\]\s]{1,2048}?):(?P<line>\d{1,20})\]")
# Twelve hex digits at least: a shorter marker stays plain text.
_LIVE = re.compile(r"\[live:(?P<digest>[0-9a-f]{12,64})" + _QUOTE + _GAP + r"\]")
_SQL = re.compile(r"```sql[ \t]*\n(?P<sql>.*?)\n```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class Citation:
    """One citation: its kind (`memory`, `doc`, `help`, `code`, `sql`, `live`), its text
    as written, and what it names."""

    kind: Literal["memory", "doc", "help", "code", "sql", "live"]
    text: str
    key: str = ""
    source_uri: str = ""
    section: tuple[str, ...] = ()
    path: str = ""
    sql: str = ""
    revision: str = ""
    # For live: the start of the receipt digest it names.
    digest: str = ""
    # For memory: the version it names, in decimal.
    version: str = ""
    # For memory, doc and live: the quote as written between its double quotes; '' for none.
    quote: str = ""

    @property
    def ref(self) -> str:
        """What a reader opens: the memory key, the document's source, the docs page or the
        code path; '' for sql and live, whose reference is what verified them."""
        return {
            "memory": self.key,
            "doc": self.source_uri,
            "help": self.path,
            "code": self.path,
        }.get(self.kind, "")


def section_path(section: str) -> tuple[str, ...]:
    """A section breadcrumb (`A > B`) as its headings."""
    return tuple(part.strip() for part in section.split(">") if part.strip())


def parse_spans(answer: str) -> list[tuple[int, int, Citation]]:
    """Every citation in `answer` with its `[start, end)` there, in text order, repeats
    kept."""
    found: list[tuple[int, int, Citation]] = []
    for m in _MEMORY.finditer(answer):
        cited = Citation("memory", m[0], key=m["key"], version=m["version"], quote=m["quote"] or "")
        found.append((m.start(), m.end(), cited))
    for m in _DOC.finditer(answer):
        cited = Citation(
            "doc",
            m[0],
            source_uri=m["uri"].strip(),
            section=section_path(m["section"] or ""),
            revision=m["revision"] or "",
            quote=m["quote"] or "",
        )
        found.append((m.start(), m.end(), cited))
    for m in _HELP.finditer(answer):
        cited = Citation("help", m[0], path=m["path"], section=section_path(m["section"] or ""))
        found.append((m.start(), m.end(), cited))
    for m in _CODE.finditer(answer):
        found.append((m.start(), m.end(), Citation("code", m[0], path=m["path"])))
    for m in _LIVE.finditer(answer):
        cited = Citation("live", m[0], digest=m["digest"], quote=m["quote"] or "")
        found.append((m.start(), m.end(), cited))
    for m in _SQL.finditer(answer):
        found.append((m.start(), m.end(), Citation("sql", m[0], sql=m["sql"])))
    return sorted(found, key=lambda span: span[0])


def parse(answer: str) -> list[Citation]:
    """Every distinct citation in `answer`, by its text, in the order it first appears."""
    seen: dict[str, Citation] = {}
    for _, _, c in parse_spans(answer):
        seen.setdefault(c.text, c)
    return list(seen.values())

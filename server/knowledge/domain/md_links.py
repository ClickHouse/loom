"""Which Markdown links of a document name a Loom document, and where they point.

The document check reports a link to a Loom document that does not exist
(`document_link_broken`); a parse stores the links it follows (`document_parses.md_links`),
so the check reads no document text. External links are never followed, so nothing is fetched.

Pure: no I/O. The link patterns run on one line at a time, so none backtracks across a
document; code spans and comments are blanked first, across the lines of one paragraph.
"""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from urllib.parse import unquote

from server.code.domain.index.repo_documents import address, is_markdown
from server.core.html_comments import OPEN, comment_close
from server.knowledge.domain.hidden_text import blank_ranges
from server.knowledge.domain.section_split import frontmatter_end, prose_lines
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection
from server.knowledge.domain.text_owner import TextOwnerKind

LINKS_MAX = 500  # not a setting: one parse row's bound; a document keeps its first 500
RAW_CHARS_MAX = 2_048  # not a setting: a stored target is cut here
KNOWLEDGE_PREFIX = "knowledge:"

_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
# An address with a host: its scheme and host, then its path up to a query or fragment.
_URL = re.compile(r"(?P<root>[A-Za-z][A-Za-z0-9+.-]*://[^/?#]*)(?P<path>[^?#]*)")
_INLINE = re.compile(
    r"(!?)\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]"  # text, one nested [..] allowed
    r"\(\s*(<[^<>\n]*>|[^\s()<>]+(?:\([^\s()<>]*\)[^\s()<>]*)*)"  # target, balanced (..) inside
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?\s*\)"  # optional title
)
# A destination that opens with `<` closes with `>`, else the line defines no link.
_REFERENCE = re.compile(r"^ {0,3}\[(?!\^)([^\]\n]+)\]:[ \t]*(<[^<>\n]*>|[^<\s]\S*)")
_TICKS = re.compile(r"`+")
# What the scan for hidden spans stops at: a backslash with the character it escapes, a
# backtick run, a comment's `<!--`.
_MARK = re.compile(rf"\\.|`+|{OPEN}", re.DOTALL)
_QUOTE_MARKS = re.compile(r"(?: {0,3}>)+ ?")
_LIST_ITEM = re.compile(r"\s*(?:[-*+]|\d{1,9}[.)])(?:\s|$)")
# A line that is a block of its own: an ATX heading, a setext underline or a rule.
_OWN_BLOCK = re.compile(r" {0,3}(?:#{1,6}(?:\s|$)|=+\s*$|([-*_])(?:[ \t]*\1)*\s*$)")

Line = tuple[int, int, str]  # (1-based line number, offset, line), as `prose_lines` yields
Target = tuple[str, str, str]  # (target_namespace, target_uri, alt_uri)


@dataclass(frozen=True)
class DocLink:
    section_key: str  # the key of the section holding the link; '' document level
    line: int  # 1-based line of the link in the stored text
    raw: str  # the target as written, angle brackets removed, cut at RAW_CHARS_MAX
    target_namespace: str  # '' the namespace the document is in: a relative link
    target_uri: str
    alt_uri: str = ""  # a second address that also satisfies the link; '' none

    def as_column(self) -> tuple[str, int, str, str, str, str]:
        """The element of the parse record's `md_links` column, in its column order."""
        return (
            self.section_key,
            self.line,
            self.raw,
            self.target_namespace,
            self.target_uri,
            self.alt_uri,
        )


@dataclass(frozen=True)
class TextLinks:
    """The links of one text the document check follows."""

    found: list[DocLink]  # at most LINKS_MAX, in text order
    cut: bool = False  # the text holds more: those past the LINKS_MAX-th are not kept


def _is_table_rule(line: str) -> bool:
    """Whether `line` is the `|---|:--:|` row under a table's header."""
    return "|" in line and "-" in line and not line.strip(" \t\r|:-")


def _paragraphs(lines: Iterable[Line]) -> Iterator[list[Line]]:
    """`lines` in the runs a code span or a comment may cross. A blank line, a heading, a
    rule, a list item, a deeper quote, a table row and a line `prose_lines` leaves out (a
    fence, an HTML block) each end the run above. In doubt a run ends: a span cut short
    reports a link that is none, one that runs on hides a broken link."""
    run: list[Line] = []
    last = depth = 0  # the line above: its number and quote depth
    table = False
    for number, offset, line in lines:
        marks = _QUOTE_MARKS.match(line)
        quoted = marks[0].count(">") if marks else 0
        body = line[marks.end() :] if marks else line
        joined = number == last + 1 and bool(body.strip())
        if joined and not table and _is_table_rule(body):
            table = True
            if run[:-1]:  # the row above is the table's header
                yield run[:-1]
                run = run[-1:]
        table = table and joined
        alone = table or _OWN_BLOCK.match(body) is not None
        if run and (not joined or alone or quoted != depth or _LIST_ITEM.match(body)):
            yield run
            run = []
        run.append((number, offset, line))
        if alone:
            yield run
            run = []
        last, depth = number, quoted
    if run:
        yield run


def _hidden_spans(text: str) -> Iterator[tuple[int, int]]:
    """The code spans and HTML comments of one paragraph, in order, read in one pass where
    whichever opens first wins. A backtick run opens a code span and the next run of the
    same length closes it, so ``a`b`` is one span; a run no later run matches, a comment
    nothing ends and an escaped opener are text. Closing runs are looked up by length and
    the search for a comment's end stops at the first with none, so the pass stays linear."""
    runs: defaultdict[int, list[int]] = defaultdict(list)  # length -> starts, in order
    for m in _TICKS.finditer(text):
        runs[m.end() - m.start()].append(m.start())
    pos = 0
    comments = True
    while mark := _MARK.search(text, pos):
        start, pos = mark.span()
        if mark[0] == OPEN:
            close = comment_close(text, start) if comments else None
            comments = close is not None
            end = close.end if close else 0
        elif mark[0][0] == "`":
            size = pos - start
            starts = runs[size]
            i = bisect_left(starts, pos)
            end = starts[i] + size if i < len(starts) else 0
        else:  # an escape: a run after it is one shorter
            continue
        if end:
            yield start, end
            pos = end


def links(
    text: str,
    sections: Sequence[DocSection],
    *,
    source_uri: str,
    owner: TextOwnerKind,
    repo: str = "",
    repo_path: str = "",
    hidden: Sequence[tuple[int, int]] = (),
) -> TextLinks:
    """Every link of `text` the document check follows, in text order, at most LINKS_MAX
    (`cut` when it holds more): inline links `[t](target "title")` and reference
    definitions `[id]: target`, outside fenced code and HTML blocks, inline code spans and
    HTML comments, which may run over the lines of a paragraph; never an image
    `![a](src)`, an autolink or a footnote. A link inside a `hidden` range
    (`hidden_text.row_ranges`) is left out, as the parse leaves out the anchors there. A
    link belongs to the section whose body holds it: one on a heading line to the section
    above, one in a document with no heading to the document."""
    text = blank_ranges(text, hidden)
    starts = [s.start for s in sections]
    out: list[DocLink] = []
    prose = list(prose_lines(text, start=frontmatter_end(text)))
    masked = blank_ranges(
        text,
        [
            (run[0][1] + start, run[0][1] + end)
            for run in _paragraphs(prose)
            for start, end in _hidden_spans("\n".join(line for _, _, line in run))
        ],
    )
    for line_no, offset, line in prose:
        clean = masked[offset : offset + len(line)]
        found = [(m.start(), m.group(2)) for m in _INLINE.finditer(clean) if not m.group(1)]
        # Blanked text before the `[` is no indentation: only blanks as written are.
        if (ref := _REFERENCE.match(clean)) and not line[: ref.start(1) - 1].strip():
            found.append((ref.start(), ref.group(2)))
        for col, written in found:
            raw = written[1:-1] if written.startswith("<") else written
            t = target(
                raw,
                source_uri=source_uri,
                owner=owner,
                repo=repo,
                repo_path=repo_path,
            )
            if t is None:
                continue
            if len(out) == LINKS_MAX:
                return TextLinks(out, cut=True)
            k = bisect_right(starts, offset + col) - 1
            key = sections[k].key if k >= 0 else DOCUMENT_KEY
            cut = [part[:RAW_CHARS_MAX] for part in (raw, *t)]
            out.append(DocLink(key, line_no, *cut))
    return TextLinks(out)


def target(
    raw: str,
    *,
    source_uri: str,
    owner: TextOwnerKind,
    repo: str = "",
    repo_path: str = "",
) -> Target | None:
    """(target_namespace, target_uri, alt_uri) of one link target; None when it names no
    Loom document this check follows. A `knowledge:` link names its namespace, its own
    too, so a page moved to another namespace still points where it did; a relative link
    points into the namespace the page is in, '' wherever that is."""
    if not raw or raw.startswith(("#", "//")):
        return None
    if raw.startswith(KNOWLEDGE_PREFIX):
        ns, _, uri = raw.removeprefix(KNOWLEDGE_PREFIX).partition("/")
        return (ns, unquote(uri.partition("#")[0]), "")
    if _SCHEME.match(raw):
        return None
    path = unquote(re.split(r"[?#]", raw, maxsplit=1)[0])
    if not path:
        return None
    if owner == "repository":
        if not is_markdown(path):
            return None
        return ("", address(repo, _relative(path, repo_path)), "")
    if owner == "loom":
        rooted = path.startswith("/")
        rel = _relative(path, source_uri) if rooted else _from_page(path, source_uri)
        # A page's link holds at its resolved address or at the path as written.
        return ("", rel, "" if rooted or path == rel else path)
    return None  # a synced page's or a file's relative links point at their origin


def _relative(path: str, base: str) -> str:
    """`path` from the root when it starts with `/`, else from `base`'s directory; a path
    that climbs above the root keeps its `../` and names nothing."""
    if path.startswith("/"):
        return posixpath.normpath(path[1:])
    return posixpath.normpath(posixpath.join(posixpath.dirname(base), path))


def _from_page(path: str, page: str) -> str:
    """`path` from the folder of the page at `page`. An address with a host keeps its
    scheme and host as written, which normpath would fold, and drops its query and
    fragment: `b.md` from `doc://story/a.md` is `doc://story/b.md`."""
    url = _URL.match(page)
    if url is None:
        return _relative(path, page)
    return url["root"] + _relative(path, url["path"] or "/")

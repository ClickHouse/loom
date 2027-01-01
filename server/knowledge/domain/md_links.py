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
from collections import defaultdict, deque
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
# Backslash escapes a delimiter in any of the three forms of a link title.
_TITLE = r"""(?:"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|\((?:\\[\s\S]|[^()\\])*\))"""
_INLINE = re.compile(
    r"(!?)\[(?:[^\[\]\n]|\[[^\[\]\n]*\])*\]"  # text, one nested [..] allowed
    r"\(\s*(<[^<>\n]*>|[^\s()<>]+(?:\([^\s()<>]*\)[^\s()<>]*)*)"  # target, balanced (..) inside
    rf"(?:\s+{_TITLE})?\s*\)"
)
# A definition starts on its own line. Its title can wrap within the paragraph.
_DEFINITION = r"^ {0,3}\[(?!\^)([^\]\n]+)\]:[ \t]*(<[^<>\n]*>|[^<\s]\S*)"
_REFERENCE = re.compile(rf"{_DEFINITION}(?:[ \t\r\n]+{_TITLE})?[ \t\r]*$", re.MULTILINE)
_BARE_REFERENCE = re.compile(rf"{_DEFINITION}[ \t\r]*$")
_TICKS = re.compile(r"`+")
# What the scan for hidden spans stops at: a backslash with the character it escapes, a
# backtick run, a comment's `<!--`.
_MARK = re.compile(rf"\\.|`+|{OPEN}", re.DOTALL)
_BLANKS = re.compile(r" *")
_QUOTE_MARK = re.compile(r" {0,3}> ?")
# A list marker, its number and the blanks after it.
_LIST_ITEM = re.compile(r"(?:[-*+]|([0-9]{1,9})[.)])(\s+|$)")
_HEADING = re.compile(r"#{1,6}(?:\s|$)")
# Under a paragraph's text, what makes it a heading; anywhere else, text or a list item.
_UNDERLINE = re.compile(r"(?:=+|-+)$")
_PIPE = re.compile(r"(?<!\\)\|")
_TABLE_RULE = re.compile(r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?")
# What opens a fence or an HTML block inside a list item or a quote.
_NO_PARAGRAPH = re.compile(r"`{3}|~{3}|<[!/?A-Za-z]")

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


def _cells(row: str) -> int:
    """How many cells the table row `row` has: a pipe at either end adds none."""
    cells = _PIPE.split(row.strip())
    return len(cells) - (not cells[0]) - (len(cells) > 1 and not cells[-1])


def _is_table_rule(line: str, header: str) -> bool:
    """Whether `line` is the `|---|:--:|` row under the table header `header`: a header
    holds a pipe and has as many cells. A lone `-` underlines a heading instead."""
    if len(line) < 2 or "|" not in header or not _TABLE_RULE.fullmatch(line):
        return False
    return _cells(line) == _cells(header)


class _Blocks:
    """Open list items by indentation width and quotes by a zero width."""

    def __init__(self) -> None:
        self.widths: list[int] = []
        self.quotes: list[int] = []

    def replace(self, held: int, new: list[int]) -> None:
        """Keep the shared prefix and index the quotes in the new suffix."""
        self.widths[held:] = new
        del self.quotes[bisect_left(self.quotes, held) :]
        self.quotes.extend(i for i, width in enumerate(new, held) if not width)

    def held(self, body: str) -> tuple[int, int]:
        """The number of blocks this line continues and the column after their marks."""
        at = 0
        for n, width in enumerate(self.widths):
            if at >= len(body):
                # A blank keeps every nested list up to the first missing quote. Jump
                # there instead of walking the same stack on every blank line.
                i = bisect_left(self.quotes, n)
                return (self.quotes[i] if i < len(self.quotes) else len(self.widths)), at
            if width:
                if body[at : at + width].strip():
                    return n, at
                at += width
            elif mark := _QUOTE_MARK.match(body, at):
                at = mark.end()
            else:
                return n, at
        return len(self.widths), at


def _opened(body: str, at: int) -> tuple[list[int], int]:
    """The quotes and list items `body` opens from column `at` on, as `_Blocks` records them,
    and the column after their marks. Four columns in, a line opens none."""
    blocks: list[int] = []
    rule = _rule_start(body)
    while True:
        if mark := _QUOTE_MARK.match(body, at):
            blocks.append(0)
            at = mark.end()
            continue
        text = _text_start(body, at)
        item = _LIST_ITEM.match(body, text) if text - at < 4 and text < rule else None
        if item is None:
            return blocks, at
        # An empty item's content, or indented code in one, starts a blank past the marker.
        empty = item.end() == len(body) or item.end() - item.start(2) > 4
        end = item.start(2) + 1 if empty else item.end()
        blocks.append(end - at)
        at = end


def _text_start(body: str, at: int) -> int:
    """The column of the first character of `body` from `at` on that is no blank."""
    blanks = _BLANKS.match(body, at)
    return blanks.end() if blanks else at


def _rule_start(body: str) -> int:
    """The column from which the end of `body` holds only one of `-*_` and blanks, when it
    holds three of it or more: a rule starts there. Past the end when there is none."""
    mark = body[-1:]
    start = len(body.rstrip(mark + " ")) if mark and mark in "-*_" else len(body)
    return start if body.count(mark, start) > 2 else len(body) + 1


def _paragraphs(lines: Iterable[Line]) -> Iterator[list[Line]]:
    """`lines` in the runs a code span or a comment may cross. A blank line, a heading, a
    rule, a list item, a new quote, a table row and a line `prose_lines` leaves out (a
    fence, an HTML block) each end the run above. As in CommonMark, a paragraph goes on
    over a line that leaves out its quote marks or its item's indentation, and inside one
    only a bullet or the number 1, with text after it, opens a list. In doubt a run ends:
    a span cut short reports a link that is none, one that runs on hides a broken link."""
    run: list[Line] = []
    last = 0  # the number of the line above
    blocks = _Blocks()
    header = ""  # the line above, when it can be a table's header
    table = False
    lazy = False  # the run is a paragraph, which may go on outside its quote or item
    for number, offset, line in lines:
        # Tabs first: one reaches a column of the line as written.
        body = line.expandtabs(4).rstrip()
        held, at = blocks.held(body)
        text = _text_start(body, at)
        blank = text >= len(body)
        if run and (blank or number != last + 1):
            yield run
            run = []
        table = table and not blank and number == last + 1
        last = number
        if blank:
            blocks.replace(held, [])
            continue
        inside = held == len(blocks.widths)
        new: list[int] = []
        item = _LIST_ITEM.match(body, text) if run and inside else None
        if not item or (int(item[1] or 1) == 1 and item.end() < len(body)):
            new, at = _opened(body, at)
            text = _text_start(body, at)
        # Four columns in, a line is code or a paragraph's text.
        flush = text - at < 4
        goes_on = inside and not new and flush
        under = bool(run) and goes_on
        rule = under and _is_table_rule(body[text:], header)
        alone = flush and (text >= _rule_start(body) or _HEADING.match(body, text) is not None)
        alone = alone or (under and not rule and _UNDERLINE.match(body, text) is not None)
        table = rule or (table and goes_on and not alone)
        if rule and run[:-1]:  # the row above is the table's header
            yield run[:-1]
            run = run[-1:]
        if run and (new or alone or table or not (inside or lazy)):
            yield run
            run = []
        header = body[text:] if flush and (inside or not run) else ""
        if not run:
            blocks.replace(held, new)
            lazy = _NO_PARAGRAPH.match(body, text) is None
        if text < len(body):
            run.append((number, offset, line))
        if run and (alone or table):
            yield run
            run = []
    if run:
        yield run


def _destinations(run: Sequence[Line]) -> Iterator[tuple[int, int]]:
    """Inline destinations and titles, including those of images."""
    for _, offset, line in run:
        if "[" in line:
            base = offset - run[0][1]
            for link in _INLINE.finditer(line):
                yield base + link.start(2), base + link.end()


def _hidden_spans(text: str, destinations: Iterator[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    """The code spans and HTML comments of one paragraph, in order, read in one pass where
    whichever opens first wins. A backtick run opens a code span and the next run of the
    same length closes it, so ``a`b`` is one span; a run no later run matches, a comment
    nothing ends and an escaped opener are text. Closing runs are looked up by length and
    the search for a comment's end stops at the first with none, so the pass stays linear."""
    if "`" not in text and OPEN not in text:
        return
    dest = next(destinations, None)
    runs: defaultdict[int, deque[int]] = defaultdict(deque)  # length -> starts, in order
    for m in _TICKS.finditer(text):
        runs[m.end() - m.start()].append(m.start())
    pos = 0
    comments = True
    while mark := _MARK.search(text, pos):
        start, pos = mark.span()
        # A marker inside a link title cannot open a span, but it can close one
        # opened before the apparent link. Keep the closing runs in the index.
        while dest and dest[1] <= start:
            dest = next(destinations, None)
        if dest and dest[0] <= start:
            pos = dest[1]
            continue
        if mark[0] == OPEN:
            close = comment_close(text, start) if comments else None
            comments = close is not None
            end = close.end if close else 0
        elif mark[0][0] == "`":
            size = pos - start
            starts = runs[size]
            while starts and starts[0] < pos:
                starts.popleft()
            end = starts[0] + size if starts else 0
        else:  # an escape: a run after it is one shorter
            continue
        if end:
            yield start, end
            pos = end


def _written_links(prose: Iterable[Line]) -> Iterator[tuple[int, int, str]]:
    """Line number, document offset and destination, in document order."""
    for run in _paragraphs(prose):
        text = "\n".join(line for _, _, line in run)
        # A title can span lines only in the leading run of definitions.
        # Once prose starts, a definition-like line cannot hide the next line.
        first = 0
        pos = 0
        while first < len(run) and (ref := _REFERENCE.match(text, pos)):
            number, offset, _ = run[first]
            yield number, offset, ref.group(2)
            pos = ref.end() + 1
            while first < len(run) and run[first][1] < run[0][1] + pos:
                first += 1
        if first:
            run = run[first:]
            text = text[pos:]
        masked = blank_ranges(text, list(_hidden_spans(text, _destinations(run))))
        for number, offset, line in run:
            start = offset - run[0][1]
            clean = masked[start : start + len(line)]
            inline = False
            for link in _INLINE.finditer(clean):
                inline = True
                if not link.group(1):
                    yield number, offset + link.start(), link.group(2)
            # After prose, follow a bare reference only if the line has no inline markup.
            if not inline and clean == line and (ref := _BARE_REFERENCE.fullmatch(line)):
                yield number, offset, ref.group(2)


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
    # Both supported forms put the destination marker against the closing bracket.
    if "](" not in text and "]:" not in text:
        return TextLinks([])
    text = blank_ranges(text, hidden)
    starts = [s.start for s in sections]
    out: list[DocLink] = []
    prose = prose_lines(text, start=frontmatter_end(text))
    for line_no, offset, written in _written_links(prose):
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
        k = bisect_right(starts, offset) - 1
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

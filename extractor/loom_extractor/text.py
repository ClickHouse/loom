"""Markdown, HTML and plain text into artifact blocks.

Markdown keeps its headings (ATX, setext, a one-line `<hN>`), paragraphs,
lists and fenced code blocks, each with its line span and character offsets;
a code block's span is its body, without the fence lines. HTML keeps the same
block kinds from its elements, with line spans, closing a block whose end tag
HTML lets the writer leave out; a data table is one block, a row per line
with its cells joined by a pipe, as a DOCX table is, and a table laying out a
page (a heading, list, `pre`, table or a second paragraph in a cell) is the
blocks its cells hold; script, style and other invisible elements are dropped.
Plain text is paragraphs: a `#` line in a log is not a heading.

HTML's hidden text is lifted out of its block into a paragraph block of its own
right after it (`attrs.hidden_text`, its reason and its line): an element with a
`hidden` attribute (not `until-found`), or an inline style of `display:none`,
`visibility:hidden`, `font-size:0`, `opacity:0` or a fill colour under 1.2:1
against the nearest background its element or an ancestor sets inline (white
when the page holds no stylesheet, else unknown, and then not judged). An element
whose `role` is `tabpanel` keeps its own `hidden`, `display` and `visibility`
from hiding it (an inactive tab). Styles follow the elements as HTML builds them:
the end tags it lets a writer leave out, the scopes an end tag or an implied end
does not close across, a slash that does not close an element that is not void
(`<div hidden/>`), a table that ends an open `p` unless the doctype says quirks
mode, what a table holds outside its cells (read under the table's parent), and
the formatting elements (`b`, `font`) it opens again after a block closed them.
Where the reader does not follow the nesting (a formatting element's end tag
across a block, a table in an open `p` under a doctype it does not know, past
MAX_STYLE_DEPTH), the artifact says hidden text was not checked.

Pure and I/O-free.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import NamedTuple

from loom_extractor.artifact import (
    Artifact,
    Block,
    Blocks,
    BlockType,
    Coverage,
    Failure,
    Lines,
    Locator,
    on_python,
)
from loom_extractor.hidden import (
    WHITE,
    Passages,
    Rgb,
    css_color,
    inline_style,
    legacy_color,
    low_contrast,
    mark,
    number,
)
from loom_extractor.markdown import (
    LIST_ITEM,
    SETEXT_UNDERLINE,
    THEMATIC_BREAK,
    atx_body,
    clean_title,
    closes_fence,
    fence_marker,
    heading_at,
    html_block,
)

# Bumped whenever these parsers' output changes, including through the heading,
# fence and title rules in `markdown`, so a changed artifact is a new one.
PARSER_VERSION = "3"  # HTML marks hidden text

# A list item that may interrupt a paragraph (CommonMark): a bullet, or an ordered
# item numbered 1, with text. A wrapped line that starts "2019. The" stays prose.
_INTERRUPTS = re.compile(r"^\s*(?:[-*+]|1[.)])\s+\S")


# A line of YAML front matter: `key: value`, a `- item`, a comment, or an indented continuation.
# A `#` at the line's start followed by a blank is a heading (`---` then `# Agenda`
# opens a deck, not front matter); an indented or unspaced `#` is a YAML comment.
_YAML_LINE = re.compile(r"^(?:[\w\"'.-]+\s*:|\s*-\s|#(?![ \t])|\s+\S)")
_YAML_KEY = re.compile(r"^[\w\"'.-]+\s*:")


class _Lines(Lines):
    """The text's lines, and the locator of a run of them."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.lines = text.split("\n")
        self.markup: set[int] = set()  # lines that are markup, not text (0-based)

    def loc(self, first: int, last: int) -> Locator:
        return Locator(
            line_start=first + 1,
            line_end=last + 1,
            char_start=self.start(first),
            char_end=self.start(last) + len(self.lines[last]),
        )

    def coverage(self, blocks: list[Block]) -> Coverage:
        """Non-blank lines, and how many land in a block's span or are markup (a
        fence line, a front-matter delimiter, a thematic break, an empty ATX
        heading): a guard against a parser change that drops a line, not a
        measure of loss within a block."""
        covered = set(self.markup)
        for b in blocks:
            covered.update(range(b.locator.line_start - 1, b.locator.line_end))
        nonblank = [i for i, line in enumerate(self.lines) if line.strip()]
        return Coverage("lines", len(nonblank), sum(1 for i in nonblank if i in covered))


def _fence(src: _Lines, acc: Blocks, i: int, marker: str) -> int:
    """The fenced code block opening on line `i`; returns the line after it."""
    lines, n = src.lines, len(src.lines)
    j = i + 1
    while j < n and not closes_fence(lines[j], marker):
        j += 1
    src.markup.update(x for x in (i, j) if x < n)  # the fences
    info = lines[i].strip().lstrip(marker[0]).split(maxsplit=1)
    first, last = i + 1, (j - 1 if j < n else n - 1)
    while j >= n and last >= first and not lines[last].strip():
        last -= 1  # an unclosed fence ends on its last text, not the file's trailing newline
    # `js title="a.js"` names the language js; the rest of the line is kept too.
    attrs = dict(zip(("language", "info"), info, strict=False))
    if first <= last:
        acc.add("code", "\n".join(lines[first : last + 1]), src.loc(first, last), **attrs)
    elif attrs:  # an empty block still holds its info string
        acc.add("code", "", src.loc(i, i), **attrs)
    return j + 1


def _front_matter(src: _Lines, acc: Blocks) -> int:
    """A leading `---` ... `---` block (YAML front matter of documentation
    pages) as one block; returns the line after it, 0 when there is none."""
    lines = src.lines
    if not lines or lines[0].strip() != "---":
        return 0
    for j in range(1, len(lines)):
        if lines[j].strip() in ("---", "..."):
            body = [x for x in lines[1:j] if x.strip()]
            if not all(_YAML_LINE.match(x) for x in body) or (
                body and not any(_YAML_KEY.match(x) for x in body)
            ):
                return 0  # a thematic break (`---` then `# Slide 1`), not front matter
            if body:
                acc.add("paragraph", "\n".join(lines[1:j]), src.loc(1, j - 1), front_matter=True)
            src.markup.update((0, j))
            return j + 1
    return 0


def _html_lines(src: _Lines, acc: Blocks, i: int, end: str) -> int:
    """An HTML block from line `i` as one paragraph, as written: to the line
    holding `end` (line `i` itself too, so `<!-->` is a whole comment), or the
    file's end; to the next blank line when `end` is ''. Returns the line after it."""
    lines, n = src.lines, len(src.lines)
    j = i
    if end:
        while j < n - 1 and end not in lines[j].lower():
            j += 1
    else:
        while j < n - 1 and lines[j + 1].strip():
            j += 1
    acc.add("paragraph", "\n".join(lines[i : j + 1]), src.loc(i, j))
    return j + 1


def _paragraph_end(lines: list[str], i: int, kind: BlockType) -> tuple[int, int]:
    """(the line after the paragraph or list item starting at line `i`, the
    depth of the setext heading it is the title of, or 0). A quote over a rule
    is no heading; an HTML block other than a line of only tags interrupts it."""
    n = len(lines)
    quoted = lines[i].lstrip().startswith(">")
    j = i + 1
    while j < n and lines[j].strip() and not fence_marker(lines[j]):
        underline = SETEXT_UNDERLINE.match(lines[j]) and len(lines[j].strip()) >= 3
        if kind == "paragraph" and underline and not quoted:
            return j, 1 if lines[j].strip()[0] == "=" else 2  # the lines above are its title
        depth, _, consumed = heading_at(lines, j)
        if (depth and consumed == 1) or atx_body(lines[j]) is not None:
            break  # an ATX or HTML heading; a setext one is this paragraph's own lines
        html = html_block(lines[j])
        if (
            THEMATIC_BREAK.match(lines[j])
            or (html and html[1])
            or (
                kind == "paragraph"
                # A quote line ends a paragraph, not the quote it continues.
                and (
                    _INTERRUPTS.match(lines[j])
                    or (not quoted and lines[j].lstrip().startswith(">"))
                )
            )
        ):
            break  # a rule, an HTML block, or a list that may interrupt a paragraph, ends it
        j += 1
    return j, 0


def markdown_blocks(text: str) -> tuple[list[Block], Coverage]:
    src = _Lines(text)
    lines, n = src.lines, len(src.lines)
    acc = Blocks()
    i = _front_matter(src, acc)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        fence = fence_marker(line)
        if fence:
            i = _fence(src, acc, i, fence)
            continue
        depth, title, consumed = heading_at(lines, i)
        if depth and title:
            acc.heading(depth, title, src.loc(i, i + consumed - 1))
            i += consumed
            continue
        body = atx_body(line)
        if body == "":  # an empty ATX heading (`# #`): markup, no title
            src.markup.add(i)
            i += 1
            continue
        if body is not None:  # one whose title cleans to nothing: a one-line paragraph
            acc.add("paragraph", line, src.loc(i, i))
            i += 1
            continue
        if THEMATIC_BREAK.match(line):  # a rule (`- - -` too, not a list item) is markup
            src.markup.add(i)
            i += 1
            continue
        html = html_block(line)
        if html:
            i = _html_lines(src, acc, i, html[0])
            continue
        kind: BlockType = "list" if LIST_ITEM.match(line) else "paragraph"
        j, setext = _paragraph_end(lines, i, kind)
        title = clean_title(" ".join(x.strip() for x in lines[i:j])) if setext else ""
        if title:
            acc.heading(setext, title, src.loc(i, j))
            i = j + 1
            continue
        acc.add(kind, "\n".join(lines[i:j]), src.loc(i, j - 1))
        i = j
    return acc.blocks, src.coverage(acc.blocks)


def paragraph_blocks(text: str) -> tuple[list[Block], Coverage]:
    """Text with no markup: one paragraph per run of non-blank lines."""
    src = _Lines(text)
    acc = Blocks()
    i, n = 0, len(src.lines)
    while i < n:
        if not src.lines[i].strip():
            i += 1
            continue
        j = i
        while j + 1 < n and src.lines[j + 1].strip():
            j += 1
        acc.add("paragraph", "\n".join(src.lines[i : j + 1]), src.loc(i, j))
        i = j + 1
    return acc.blocks, src.coverage(acc.blocks)


_HIDDEN = {"script", "style", "template", "noscript", "head", "svg", "title"}
# What may sit in a <head>; any other start tag ends one left unclosed, as HTML parsing does.
_HEAD_CONTENT = {"title", "meta", "link", "base", "style", "script", "noscript", "template"}
_HEADINGS = {f"h{d}": d for d in range(1, 7)}
_BLOCK_TAGS: dict[str, BlockType] = {
    "p": "paragraph",
    "pre": "code",
    "li": "list",
    "blockquote": "paragraph",
    # A cell outside a table, or in one that lays out a page.
    "td": "paragraph",
    "th": "paragraph",
    "dd": "paragraph",
    "dt": "paragraph",
}
# Elements whose end closes any block left open inside them.
_CONTAINERS = {
    "div",
    "section",
    "article",
    "body",
    "ul",
    "ol",
    "table",
    "tr",
    "dl",
    "main",
    "header",
    "footer",
    "nav",
    "aside",
    "figure",
    "form",
    "details",
    "summary",
    "caption",  # outside a table a container: it opens no block
}


def _lines(data: str, line: int) -> tuple[int, int]:
    """The lines `data`'s text starts and ends on, `data` starting on `line`."""
    lead = data[: len(data) - len(data.lstrip())].count("\n")
    return line + lead, line + data.rstrip().count("\n")


@dataclass
class _Open:
    tag: str
    line: int
    parts: list[str] = field(default_factory=list)
    passages: Passages = field(default_factory=Passages)  # its hidden text, lifted out
    first_line: int = 0  # the line its first text starts on
    last_line: int = 0  # the line its last text ends on
    containers: int = 0  # containers opened inside it and not closed yet
    has_paragraphs: bool = False  # its own `<p>`s, for `<li><p>a</p><p>b</p></li>`
    open_paragraphs: int = 0  # those not closed yet
    colspan: int = 1  # the columns a table cell spans
    rowspan: int = 1  # the rows it spans

    def text(self) -> str:
        """Its text, each run of spacing one space."""
        return " ".join("".join(self.parts).split())

    def take(self, data: str, line: int, hidden: str = "") -> None:
        """Append `data`, which starts on `line`, to its text, or with a `hidden`
        reason to its hidden passages."""
        first, last = _lines(data, line)
        if self.passages.add(data, hidden, first, last):
            return
        self.parts.append(data)
        if data.strip():
            self.first_line = self.first_line or first
            self.last_line = last

    def span(self) -> Locator:
        first = self.first_line or self.line
        return Locator(line_start=first, line_end=max(first, self.last_line))


def _visible(text: str) -> int:
    return len("".join(text.split()))


# A table whose cell holds one of these lays out a page rather than holding data: its
# cells are read as the blocks they hold, as any other element's are.
_LAYOUT = {*_HEADINGS, "pre", "ul", "ol", "dl", "table"}
# A second paragraph in a cell lays the table out too: a page set in a table's cells (an
# email, an old page) keeps its paragraphs, where one paragraph a cell is still data.
_PARAGRAPHS = {"p", "blockquote"}
_ROW_GROUPS = {"thead", "tbody", "tfoot"}
_CELLS = {"td", "th"}
_ENDS_CAPTION = {"caption", "tr", *_CELLS, *_ROW_GROUPS}  # what ends a caption left open
_SPANS = {"colspan": 1_000, "rowspan": 65_534}  # HTML's own bounds
_MAX_PLACING = 1_000_000  # the steps placing a table's cells may take; past it every cell is kept
# HTML's non-negative integer: ASCII spacing, then `+`, or `-` before a zero (`-0` is 0).
_DIGITS = re.compile(r"[\t\n\f\r ]*(?:\+|-(?=0+(?![0-9])))?0*([0-9]+)")
# More digits than either bound has: a longer number is past both, so it is not read.
_SPAN_DIGITS = len(str(max(_SPANS.values()))) + 1


def _span(attrs: list[tuple[str, str | None]], name: str) -> int:
    """A cell's `colspan` or `rowspan` as HTML reads it: after ASCII spacing and a
    `+` (or the `-` of `-0`), its leading digits (`2px` is 2), 1 when it has none or
    is negative, at most HTML's bound; a rowspan of 0 reaches to the end of its row
    group."""
    # the first of a repeated attribute, as HTML keeps it
    m = _DIGITS.match(next((v for k, v in attrs if k == name), None) or "")
    if m is None:
        return 1
    n = int(m.group(1)) if len(m.group(1)) <= _SPAN_DIGITS else _SPANS[name]
    return _SPANS[name] if n == 0 and name == "rowspan" else min(max(n, 1), _SPANS[name])


class _Placed(NamedTuple):
    """A cell where HTML places it, or the columns a `rowspan` carries down into a
    row (an empty cell there)."""

    start: int  # the first column it fills
    span: int  # the columns it fills
    text: str
    kept: bool  # kept whatever its columns: it, or the cell carried down, holds text


class _Held(NamedTuple):
    """Columns a `rowspan` holds in the rows below the cell's own."""

    start: int
    end: int  # past the last column
    rows: int  # the rows below it still holds
    kept: bool  # whether the cell holds text, so what it carries down is kept


def _grid(t: _Table, texts: list[list[str]]) -> list[list[_Placed]] | None:
    """The table's rows with each cell where HTML places it: a cell a `rowspan`
    carries down holds its columns in the rows below, as an empty cell there, until
    its row group ends. None past `_MAX_PLACING` steps, for a table built to cost
    more."""
    held: list[_Held] = []
    out: list[list[_Placed]] = []
    steps = 0
    for i, (row, row_texts) in enumerate(zip(t.rows, texts, strict=True)):
        if i in t.groups:
            held = []
        held.sort()
        at, k = 0, 0
        cells: list[_Placed] = []
        below: list[_Held] = []
        for cell, text in zip(row, row_texts, strict=True):
            while k < len(held) and held[k].start <= at:
                if held[k].end > at:
                    cells.append(_Placed(at, held[k].end - at, "", held[k].kept))
                    at = held[k].end
                k += 1
            cells.append(_Placed(at, cell.colspan, text, bool(text)))
            if cell.rowspan > 1:
                below.append(_Held(at, at + cell.colspan, cell.rowspan - 1, bool(text)))
            at += cell.colspan
        steps += len(held) + len(row)
        if steps > _MAX_PLACING:
            return None
        out.append(cells)
        held = [h._replace(rows=h.rows - 1) for h in held if h.rows > 1] + below
    return out


def _holds_own(own: list[int], at: int, span: int) -> bool:
    """Whether a column from `at` across `span` is one a cell of its own fills
    (`own`, sorted)."""
    i = bisect.bisect_left(own, at)
    return i < len(own) and own[i] < at + span


# One of these in no cell ends the table, its end tag left out or not, so a table left
# open does not hold the rest of the page.
_ENDS_TABLE = {*_LAYOUT, "li", "dd", "dt"}
# The tags that separate the words around them; inline markup (`b`, `a`) does not.
_SEPARATING = {*_BLOCK_TAGS, *_CONTAINERS, *_HEADINGS, "br", "hr"}


@dataclass
class _Table:
    """A table being read: its rows, each its cells."""

    rows: list[list[_Open]] = field(default_factory=list)
    cell: _Open | None = None  # the cell text goes to; None between cells
    row_open: bool = False  # a row started and not ended: a cell joins it
    caption: _Open | None = None  # an open `<caption>`
    # Its cells, captions and runs of text in no cell (as a browser shows apart), in order.
    order: list[_Open] = field(default_factory=list)
    loose: _Open | None = None  # the run of text in no cell read now
    caption_tables: int = 0  # tables opened inside its open caption: their text is the caption's
    groups: set[int] = field(default_factory=set)  # the rows a row group starts at

    def end_cell_or_caption(self) -> None:
        self.cell, self.caption = None, None

    def open_row(self) -> None:
        self.end_cell_or_caption()
        self.rows.append([])
        self.row_open, self.loose = True, None

    def end_row(self) -> None:
        self.end_cell_or_caption()
        self.row_open = False

    def end_group(self) -> None:
        """A row group starts or ends: the open row ends, and so does any rowspan."""
        self.end_row()
        self.groups.add(len(self.rows))

    def open_caption(self, line: int) -> None:
        """A caption, which ends one still open (as HTML ends it)."""
        self.end_group()  # a caption ends the open row and its row group, as HTML ends them
        self.loose, self.caption = None, _Open("caption", line)
        self.order.append(self.caption)

    def open_cell(self, tag: str, line: int, colspan: int, rowspan: int) -> None:
        self.end_cell_or_caption()
        if not self.row_open:
            self.open_row()  # a cell after a row ended starts the next row, as HTML says
        self.cell, self.loose = _Open(tag, line, colspan=colspan, rowspan=rowspan), None
        self.rows[-1].append(self.cell)
        self.order.append(self.cell)

    def text_target(self, line: int) -> _Open:
        """What the table's text goes to now."""
        if self.caption is not None:
            return self.caption
        if self.cell is not None:
            return self.cell
        if self.loose is None:
            self.loose = _Open("", line)
            self.order.append(self.loose)
        return self.loose

    def separate(self, tag: str, line: int) -> None:
        """The words around `tag` kept apart, if it is one that separates them; a
        paragraph or a container's text in no cell is a run of its own."""
        if (
            self.cell is None
            and self.caption is None
            and (tag in _BLOCK_TAGS or tag in _CONTAINERS)
        ):
            self.loose = None  # the next text in no cell starts a run: nothing to keep apart
        elif tag in _SEPARATING:
            self.text_target(line).take("\n", line)


# Elements that hold no text, so push no style: the void ones, and a column group, which
# holds only columns (text in one goes before its table, as it would in no column group).
_TEXTLESS = frozenset(
    "area base br col colgroup embed hr img input link meta source track wbr".split()
)
# HTML's scopes: the open elements a search for the nearest open element of a name
# stops at, so a stray end tag or an implied end never ends a hidden element early.
# MathML's text elements are among them; SVG and template contents are not read.
_SCOPE = frozenset(
    "applet caption html table td th marquee object mi mo mn ms mtext annotation-xml".split()
)
_BUTTON_SCOPE = _SCOPE | {"button"}
_LIST_SCOPE = _SCOPE | {"ol", "ul"}
_TABLE_SCOPE = frozenset({"html", "table", "template"})
_HEADING_TAGS = frozenset(_HEADINGS)
# The start tags that end an open `p`; a table ends one outside quirks mode (`_quirks`).
_ENDS_P = frozenset(
    "address article aside blockquote center details dialog dir div dl fieldset figcaption"
    " figure footer form h1 h2 h3 h4 h5 h6 header hgroup hr listing main menu nav ol p plaintext"
    " pre search section summary ul xmp".split()
)
_CLOSES_P = (frozenset({"p"}), _BUTTON_SCOPE)
_GROUPS = frozenset({"thead", "tbody", "tfoot"})
_TABLE_PARTS = frozenset({"table", "caption", "colgroup", "col", "tr", "td", "th", *_GROUPS})
# HTML's special elements (those that can be open): an inline element's end tag does
# not close across one.
_SPECIAL = frozenset(
    "address applet article aside blockquote body button caption center col colgroup dd details"
    " dir div dl dt fieldset figcaption figure footer form frame frameset h1 h2 h3 h4 h5 h6 header"
    " hgroup hr html iframe li listing main marquee menu nav noembed noframes object ol p plaintext"
    " pre search section select summary table tbody td template textarea tfoot th thead tr ul xmp"
    " mi mo mn ms mtext annotation-xml".split()
)
_ITEM_STOPS = _SPECIAL - {"address", "div", "p"}  # what an `li`, `dd` or `dt` does not end across
# For each start tag that ends elements HTML lets a writer leave open, in order: the
# names it ends, and the names an open element of which, above that one, stops it.
_IMPLIED: dict[str, tuple[tuple[frozenset[str], frozenset[str]], ...]] = {
    **dict.fromkeys(_ENDS_P, (_CLOSES_P,)),
    "li": ((frozenset({"li"}), _ITEM_STOPS), _CLOSES_P),
    **dict.fromkeys(("dd", "dt"), ((frozenset({"dd", "dt"}), _ITEM_STOPS), _CLOSES_P)),
    "button": ((frozenset({"button"}), _SCOPE),),
}
# The start tags that end the current element when it is one of these names.
_ENDS_CURRENT = {
    **dict.fromkeys(_HEADINGS, _HEADING_TAGS),
    **dict.fromkeys(("option", "optgroup"), frozenset({"option"})),
}
# The elements whose end tags HTML implies; inside a `ruby`, a start tag of `_ENDS_RUBY`
# ends the current element while it is one of them.
_IMPLIED_ENDS = frozenset("dd dt li optgroup option p rb rp rt rtc".split())
_ENDS_RUBY = {
    **dict.fromkeys(("rb", "rtc"), _IMPLIED_ENDS),
    **dict.fromkeys(("rp", "rt"), _IMPLIED_ENDS - {"rtc"}),
}
# Inside a table, a table part's start tag ends what is open inside the nearest open one
# of these: a cell, a caption, and what the table holds outside its cells.
_CONTEXT = {
    **dict.fromkeys(("td", "th"), frozenset({"tr", *_GROUPS, "table"})),
    "tr": frozenset({*_GROUPS, "table"}),
    **dict.fromkeys(("caption", "colgroup", "col", *_GROUPS), frozenset({"table"})),
}
# The row group and the row HTML opens around a row or a cell put straight into a
# table or a row group, so that their end tags find them.
_IMPLIED_ROWS = {
    ("tr", "table"): ("tbody",),
    **{(cell, "table"): ("tbody", "tr") for cell in ("td", "th")},
    **{(cell, group): ("tr",) for cell in ("td", "th") for group in _GROUPS},
}
# A table's own elements, which hold no text: what goes into one goes before the
# table, under the table's parent (HTML's foster parenting).
_FOSTERING = frozenset({"table", "tbody", "thead", "tfoot", "tr"})
# The nearest open one of these says whether a start tag goes into a table's cells.
_TABLE_MODES = frozenset({*_FOSTERING, "td", "th", "caption"})
# What an end tag does not close across, by its name: a table part's stops at a
# table, `</p>` at its button scope, `</li>` at its list item scope, `</dialog>` and
# a special element's at its scope (`_SCOPE`), and any other element's at a special one.
_END_STOPS = {
    **dict.fromkeys(_TABLE_PARTS, _TABLE_SCOPE),
    "p": _BUTTON_SCOPE,
    "li": _LIST_SCOPE,
    "dialog": _SCOPE,
}
# Every set of names a search stops at: where their open elements lie is kept.
_STOP_SETS = frozenset(
    {stops for closes in _IMPLIED.values() for _, stops in closes}
    | set(_END_STOPS.values())
    | {_SCOPE, _SPECIAL}
)
# HTML's formatting elements: one a block closed opens again before the next text or
# inline element, with its attributes, up to its own end tag or the end of its cell.
_FORMATTING = frozenset("a b big code em font i nobr s small strike strong tt u".split())
# Where that stops: a cell, a caption or an object. Closing a cell or a caption, or an
# object's end tag, drops what was listed since the last one (HTML's markers).
_CELL_MARKERS = frozenset({*_CELLS, "caption"})
_OBJECTS = frozenset({"applet", "marquee", "object"})
_MARKERS = _CELL_MARKERS | _OBJECTS
# The start tags HTML does not open formatting elements again before (`xmp` does).
_NO_REOPEN = (
    (_ENDS_P - {"xmp"})
    | _TABLE_PARTS
    | frozenset(
        "li dd dt textarea iframe noembed param source track base basefont bgsound link meta"
        " noframes frame body frameset html rb rp rt rtc".split()
    )
)
MAX_FORMATTING = 64  # not a setting: the formatting elements followed since a cell's start
# The attributes that can change whether an element's text shows.
_STYLED = frozenset({"style", "hidden", "bgcolor", "background", "color", "text", "role"})
_LEGACY_COLOR = {"font": "color", "body": "text"}  # the attribute that sets an element's colour
_BGCOLOR = frozenset("body table thead tbody tfoot tr td th marquee".split())  # paint `bgcolor`
_BACKGROUND = _BGCOLOR - {"marquee"}  # the elements whose `background` attribute is an image
MAX_STYLE_DEPTH = 1024  # not a setting: the open elements whose styles are followed
_DEPTH_WARNING = "nested past 1024 elements: hidden text was not checked below that depth"
_ADOPTION_WARNING = (
    "a formatting element's end tag crosses a block, which is not followed:"
    " hidden text was not checked after it"
)
_FORMATTING_WARNING = (
    f"more than {MAX_FORMATTING} formatting elements left open:"
    " hidden text was not checked after them"
)
_MODE_WARNING = (
    "a table in an open paragraph under a doctype whose mode is not known:"
    " hidden text was not checked after it"
)
# A doctype as the parser hands it over: its name, then `public` or `system` and
# up to two quoted identifiers.
_DOCTYPE = re.compile(
    r"doctype\s+([^\s>]+)\s*(?:(public|system)\s*(\"[^\"]*\"|'[^']*')\s*(\"[^\"]*\"|'[^']*')?)?\s*",
    re.I | re.A,
)
# Public identifiers of pages in no quirks mode or limited quirks mode, where a table
# ends an open `p`; a transitional HTML 4.01 one is in quirks mode without a system
# identifier.
_STANDARD_IDS = ("-//w3c//dtd xhtml ", "-//w3c//dtd html 4.01//")
_TRANSITIONAL_IDS = ("-//w3c//dtd html 4.01 transitional//", "-//w3c//dtd html 4.01 frameset//")
_ZERO_SIZE = re.compile(r"[+-]?(?:0+\.?0*|\.0+)(?:[a-z]+|%)?")
# A size that does not scale its parent's (so lifts a zero one); `em`, `%` and the
# other relative sizes of a zero size are zero.
_ABSOLUTE_SIZE = re.compile(
    r"(?:\d+\.?\d*|\.\d+)(?:px|pt|pc|mm|cm|in|q|rem|vw|vh|vmin|vmax)"
    r"|(?:xx?x?-)?(?:small|large)|medium"
)
_TOKEN = re.compile(r"[^\s(]+\([^)]*\)?|\S+")
# A `background` or `background-image` that shows what is behind it.
_NO_IMAGE = frozenset({"none", "transparent", "inherit", "initial", "unset"})
# What clips an element's background to its text (gradient text), shown through it.
_CLIPS = ("background", "background-clip", "-webkit-background-clip")
_STROKES = frozenset({"-webkit-text-stroke", "-webkit-text-stroke-width"})
_STYLE_TAG = re.compile(r"<style\b", re.I)
_LINK_TAG = re.compile(r"<link\b", re.I)
_STYLESHEET = re.compile(r"\bstylesheet\b", re.I)


def _has_stylesheet(text: str) -> bool:
    """Whether the page holds a stylesheet, a `<style>` element or a stylesheet
    `<link>`, whose rules may set any element's colours. One pass: each link is
    read to its own `>`."""
    if _STYLE_TAG.search(text):
        return True
    at = 0
    while (m := _LINK_TAG.search(text, at)) is not None:
        end = text.find(">", m.end())
        if _STYLESHEET.search(text, m.end(), end if end >= 0 else len(text)):
            return True
        if end < 0:
            return False
        at = end
    return False


def _quirks(decl: str) -> bool | None:
    """Whether the doctype `decl` puts its page in quirks mode, where a table does not
    end an open `p`: not for `<!DOCTYPE html>` or a strict, XHTML or transitional
    HTML 4.01 one with its system identifier; yes for one naming no `html` or a
    transitional HTML 4.01 one without; None for any other, whose mode is not known."""
    m = _DOCTYPE.fullmatch(decl)
    if m is None:
        return None
    name, keyword, first, second = m.groups()
    if name.lower() != "html":
        return True
    if keyword is None:
        return False
    ident = first[1:-1].lower()
    if keyword.lower() == "system":
        return False if ident == "about:legacy-compat" and second is None else None
    if ident.startswith(_STANDARD_IDS):
        return False
    return second is None if ident.startswith(_TRANSITIONAL_IDS) else None


def _clips(style: dict[str, str]) -> bool:
    """Whether a style clips its background to its text, so the text shows it."""
    return any(
        t == "text" for k in _CLIPS for t in _TOKEN.findall(style.get(k, "").replace(",", " "))
    )


def _strokes(name: str, value: str, inherited: bool) -> bool:
    """Whether a stroke declaration outlines the text: a width that is not zero does.
    A shorthand's tokens that are no colour are its width; with none it is zero."""
    if value in ("inherit", "unset"):
        return inherited
    if name == "-webkit-text-stroke":
        widths = [t for t in _TOKEN.findall(value) if css_color(t) is None]
    else:
        widths = [value]
    return any(w != "initial" and not _ZERO_SIZE.fullmatch(w) for w in widths)


def _shorthand(value: str) -> tuple[str, bool]:
    """A `background` shorthand's colour (`transparent` when it names none) and whether
    something may paint over it: an image, a gradient, or a value not read (`var()`,
    no colour) may."""
    if value in _NO_IMAGE:
        return "transparent", False
    tokens = _TOKEN.findall(value)
    colours = [t for t in tokens if css_color(t) is not None]
    image = not colours or any("(" in t and css_color(t) is None for t in tokens)
    return (colours[0] if colours else "transparent"), image


@dataclass(frozen=True)
class _Css:
    """What the inline styles and attributes of an element and its ancestors say
    about whether its text shows."""

    absolute: str = ""  # hidden_attribute | display_none | opacity_zero, for the whole subtree
    invisible: bool = False  # visibility:hidden in force (a child's visibility:visible lifts it)
    zero_size: bool = False  # font-size:0 in force (a child's own absolute size lifts it)
    color: Rgb | str | None = None  # the text colour, `transparent`, or None when unknown
    fill: Rgb | str | None = "currentcolor"  # -webkit-text-fill-color; `currentcolor` is `color`
    background: Rgb | None = None  # the nearest known background; None when unknown
    stroked: bool = False  # a -webkit-text-stroke of some width outlines the text: not judged
    clipped: bool = False  # a background clipped to the text shows through it: not judged

    def reason(self) -> str:
        """Why text under these styles is hidden, '' when it shows."""
        if self.absolute:
            return self.absolute
        if self.invisible:
            return "visibility_hidden"
        if self.zero_size:
            return "font_size_zero"
        paint = self.color if self.fill == "currentcolor" else self.fill
        if not (self.stroked or self.clipped) and (
            paint == "transparent"
            or (
                isinstance(paint, tuple)
                and self.background is not None
                and low_contrast(paint, self.background)
            )
        ):
            return "color_matches_background"
        return ""

    def child(self, tag: str, attrs: dict[str, str]) -> _Css:
        """The styles of a child element `tag` with `attrs`, under these."""
        style = inline_style(attrs.get("style", ""))
        panel = "tabpanel" in attrs.get("role", "").lower().split()
        own = ""
        # HTML matches `until-found` exactly: any other value, spaced too, hides
        if "hidden" in attrs and attrs["hidden"].lower() != "until-found" and not panel:
            own = "hidden_attribute"
        elif style.get("display") == "none" and not panel:
            own = "display_none"
        elif (opacity := number(style.get("opacity", "1"))) is not None and opacity <= 0:
            own = "opacity_zero"
        visibility = style.get("visibility")
        invisible = self.invisible
        if visibility in ("hidden", "collapse") and not panel:
            invisible = True
        elif visibility == "visible":
            invisible = False
        size = style.get("font-size")
        zero_size = self.zero_size
        if size is not None and _ZERO_SIZE.fullmatch(size):
            zero_size = True
        elif size is not None and _ABSOLUTE_SIZE.fullmatch(size):
            zero_size = False
        legacy = attrs.get(_LEGACY_COLOR[tag]) if tag in _LEGACY_COLOR else None
        color = self._color(style, legacy)
        stroked = self.stroked
        for name, value in style.items():
            if name in _STROKES:
                stroked = _strokes(name, value, stroked)
        return _Css(
            self.absolute or own,
            invisible,
            zero_size,
            color,
            self._fill(style.get("-webkit-text-fill-color")),
            self._background(style, tag, attrs, color),
            stroked,
            self.clipped or _clips(style),
        )

    def _color(self, style: dict[str, str], legacy: str | None) -> Rgb | str | None:
        """`color`, else the colour of a legacy attribute that parses, else the parent's."""
        if "color" in style:
            color = css_color(style["color"])
            return self.color if color in ("inherit", "currentcolor") else color
        known = legacy_color(legacy) if legacy is not None else None
        return self.color if known is None else known

    def _fill(self, value: str | None) -> Rgb | str | None:
        if value is None:
            return self.fill
        fill = css_color(value)
        return self.fill if fill == "inherit" else fill

    def _background(
        self, style: dict[str, str], tag: str, attrs: dict[str, str], color: Rgb | str | None
    ) -> Rgb | None:
        """The background an element paints over the one behind it: the colour of
        `background` or `background-color`, whichever is declared last, else the
        `bgcolor` a table's element or the body sets (`currentcolor` is its text
        colour). An image, a gradient or a value not read (a `background` with no
        colour, any `background-image`, a table's or the body's `background`
        attribute) leaves it unknown."""
        value: str | None = None
        image = tag in _BACKGROUND and bool(attrs.get("background", "").strip())
        for name, declared in style.items():
            if name == "background":
                value, image = _shorthand(declared)
            elif name == "background-color":
                value = declared
            elif name == "background-image":
                image = declared not in _NO_IMAGE
        if image:
            return None
        if value is not None:
            painted = css_color(value)
            return self._layer(color if painted == "currentcolor" else painted)
        bgcolor = legacy_color(attrs["bgcolor"]) if tag in _BGCOLOR and "bgcolor" in attrs else None
        return self.background if bgcolor is None else bgcolor

    def _layer(self, color: Rgb | str | None) -> Rgb | None:
        """A background colour over this one: transparent shows this one through."""
        if color in ("transparent", "inherit"):
            return self.background
        return color if isinstance(color, tuple) else None


class _Element(NamedTuple):
    """An open element and the styles its text reads under."""

    tag: str
    css: _Css
    places: tuple[list[int], ...]  # the lists of places in `_Elements` it is in


class _Listed(NamedTuple):
    """A formatting element HTML may open again: its tag and attributes, and the
    element it opened, open while the stack holds it at `at`."""

    tag: str
    attrs: dict[str, str]
    element: _Element
    at: int


class _Formatting:
    """HTML's list of active formatting elements: those opened and not ended by their
    own end tag, None marking where a cell, a caption or an object starts."""

    def __init__(self) -> None:
        self.entries: list[_Listed | None] = []

    def find(self, tag: str) -> tuple[int, _Listed] | None:
        """The last entry of `tag` after the last marker, and where it is."""
        for i in range(len(self.entries) - 1, -1, -1):
            entry = self.entries[i]
            if entry is None:
                return None
            if entry.tag == tag:
                return i, entry
        return None

    def add(self, entry: _Listed) -> bool:
        """List `entry`, dropping the earliest of three alike after the last marker, as
        HTML does; False, listing nothing, past MAX_FORMATTING entries there."""
        start = len(self.entries)
        while start and self.entries[start - 1] is not None:
            start -= 1
        alike = [
            i
            for i in range(start, len(self.entries))
            if (e := self.entries[i]) and (e.tag, e.attrs) == (entry.tag, entry.attrs)
        ]
        if len(alike) >= 3:
            del self.entries[alike[0]]
        elif len(self.entries) - start >= MAX_FORMATTING:
            return False
        self.entries.append(entry)
        return True

    def clear_to_marker(self) -> None:
        while self.entries and self.entries.pop() is not None:
            pass


class _Elements:
    """The open elements, each with its styles, as HTML nests them, and the formatting
    elements HTML may open again. Where the nearest open element of each name lies,
    and of each set of names a search stops at, is kept as elements open and close,
    so finding one walks nothing."""

    def __init__(self, root: _Css) -> None:
        self._root = root  # what text outside any element reads under
        self._open: list[_Element] = []
        self._names: dict[str, list[int]] = {}  # each open name's places, nearest last
        self._stops: dict[frozenset[str], list[int]] = {s: [] for s in _STOP_SETS}  # likewise
        self.formatting = _Formatting()

    def __len__(self) -> int:
        return len(self._open)

    def has(self, name: str) -> bool:
        return name in self._names

    def current(self) -> str:
        """The current element's name, '' when none is open."""
        return self._open[-1].tag if self._open else ""

    def css(self) -> _Css:
        return self._open[-1].css if self._open else self._root

    def insertion_css(self) -> _Css:
        """The styles of what goes in now: the current element's, or when that is one of
        a table's own elements, the table's parent's, as HTML puts it before the table."""
        if self.current() in _FOSTERING:
            at = self._names["table"][-1]
            return self._open[at - 1].css if at else self._root
        return self.css()

    def fostering(self) -> bool:
        """Whether the current element is one of a table's own, which holds no text."""
        return self.current() in _FOSTERING

    def in_table_body(self) -> bool:
        """Whether a start tag now goes into a table outside its cells and captions."""
        at = self.nearest(_TABLE_MODES)
        return at >= 0 and self._open[at].tag in _FOSTERING

    def push(self, tag: str, css: _Css) -> _Element:
        at = len(self._open)
        names = self._names.setdefault(tag, [])
        places = (names, *(p for stops, p in self._stops.items() if tag in stops))
        for p in places:
            p.append(at)
        element = _Element(tag, css, places)
        self._open.append(element)
        if tag in _MARKERS:
            self.formatting.entries.append(None)
        return element

    def is_open(self, listed: _Listed) -> bool:
        return listed.at < len(self._open) and self._open[listed.at] is listed.element

    def in_scope(self, name: str, stops: frozenset[str] = _SCOPE) -> bool:
        at = self.nearest((name,))
        return at >= 0 and not self.above(at, stops)

    def above(self, at: int, stops: frozenset[str]) -> bool:
        """Whether an open element of `stops` lies above the one at `at`."""
        stop = self._stops[stops]
        return bool(stop) and stop[-1] > at

    def close(self, names: Iterable[str], stops: frozenset[str]) -> bool:
        """Close the nearest open element of `names`, and those inside it, unless an
        open element of `stops` lies above it; whether it closed one."""
        at = self.nearest(names)
        if at < 0 or self.above(at, stops):
            return False
        self.close_from(at)
        return True

    def close_current(self, names: frozenset[str]) -> None:
        """Close the current element if it is one of `names`."""
        if self._open and self._open[-1].tag in names:
            self.close_from(len(self._open) - 1)

    def close_while(self, names: frozenset[str]) -> None:
        """Close the current element while it is one of `names`."""
        while self._open and self._open[-1].tag in names:
            self.close_from(len(self._open) - 1)

    def clear_to(self, names: frozenset[str]) -> None:
        """Close what is open inside the nearest open element of `names`."""
        self.close_from(self.nearest(names) + 1)

    def nearest(self, names: Iterable[str]) -> int:
        """Where the nearest open element of `names` is, -1 when none is open."""
        return max((p[-1] for n in names if (p := self._names.get(n))), default=-1)

    def close_from(self, at: int) -> None:
        """Close the open element at `at` and those inside it; a cell or a caption
        closing drops the formatting elements listed since the last marker."""
        closed = self._open[at:]
        for element in reversed(closed):
            for p in element.places:
                p.pop()
            if element.places and not element.places[0]:
                del self._names[element.tag]
        del self._open[at:]
        if any(element.tag in _CELL_MARKERS for element in closed):
            self.formatting.clear_to_marker()

    def take_out(self, at: int) -> None:
        """End the open element at `at` while those inside it stay open, as `</form>`
        does: its place holds its styles, which theirs were read under, and no name."""
        element = self._open[at]
        for p in element.places:
            p.remove(at)
        if not element.places[0]:
            del self._names[element.tag]
        self._open[at] = _Element("", element.css, ())


class _HTMLBlocks(HTMLParser):
    """Block elements into blocks. A block closes at its own end tag, at the
    start of the next block, at the end of its container, or at the end of the
    document, so an omitted `</p>`, `</li>` or `</td>` loses no text, and an
    implicitly closed block's span ends on its own last line of text. Every
    visible character outside hidden elements lands in a block; `seen` counts
    them for the coverage record."""

    def __init__(self, stylesheet: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.acc = Blocks()
        # The open elements' styles; text outside any reads on a white page unless a
        # stylesheet may set its background.
        self._styles = _Elements(_Css(background=None if stylesheet else WHITE))
        self._unpushed = 0  # elements opened past MAX_STYLE_DEPTH, so not followed
        self._deep_hidden = ""  # why the rest of the page hides, once an element past it hid
        self.unchecked: dict[str, None] = {}  # why hidden text was not checked, in order
        self._quirks: bool | None = True  # no doctype: quirks mode; None when not known
        self._form = False  # a form started and no `</form>` read since: another is ignored
        self._initial = True  # nothing read yet but comments and spacing: a doctype counts
        # Hidden elements open, by tag: counts, not a stack, so nesting costs
        # nothing per tag (an end tag closes the latest of its kind).
        self._hidden: dict[str, int] = {}
        self.hidden_seen = 0  # visible characters inside the hidden elements now open
        self.title = ""  # the text of the page's `<title>`
        self._open: _Open | None = None
        self._loose: _Open | None = None  # text outside any block element
        self._table: _Table | None = None
        self.separators = 0  # the pipes joining table cells, which are no text of the page
        self.seen = 0

    def _flush_loose(self) -> None:
        if self._loose is not None:
            text = self._loose.text()
            if text:
                self.acc.add("paragraph", text, self._loose.span())
            self._lift(self._loose)
            self._loose = None

    def _lift(self, o: _Open) -> None:
        """The hidden passages read in `o`, each a paragraph block after it."""
        for p in o.passages.read():
            loc = Locator(line_start=p.first, line_end=max(p.first, p.last))
            self.acc.add("paragraph", p.text, loc, hidden_text=mark(p.reason, f"line {p.first}"))

    def _unchecked(self, warning: str) -> None:
        """Hidden text was not checked somewhere, for the reason `warning` gives."""
        self.unchecked[warning] = None

    def handle_decl(self, decl: str) -> None:
        if self._initial and decl[:7].lower() == "doctype":
            self._quirks = _quirks(decl)
        self._initial = False

    def _push(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """A start tag: the elements it ends leave the stack, the formatting elements a
        block closed open again before it, and unless it is void, or a table's part
        outside a table (which HTML ignores), it goes on with its styles. Past
        MAX_STYLE_DEPTH what a start tag ends is not known, so it ends nothing."""
        s = self._styles
        # the first of a repeated attribute, as HTML keeps it
        named = {k: v or "" for k, v in reversed(attrs)}
        if tag == "form" and not self._unpushed:
            if self._form:
                return  # ignored, as HTML ignores a form while one is started
            self._form = True
            if s.in_table_body():
                return  # HTML closes it at once there
        if not self._unpushed:
            self._close_implied(tag)
            if tag not in _NO_REOPEN:
                self._reopen()
            if tag == "nobr" and s.in_scope("nobr"):
                self._adopt("nobr")
                self._reopen()
        if tag in _TEXTLESS or (tag in _CONTEXT and not s.has("table")):
            return
        for implied in _IMPLIED_ROWS.get((tag, s.current()), ()):
            self._open_element(implied, {})
        element = self._open_element(tag, named)
        if element is not None and tag in _FORMATTING:
            if not s.formatting.add(_Listed(tag, named, element, len(s) - 1)):
                self._unchecked(_FORMATTING_WARNING)

    def _close_implied(self, tag: str) -> None:
        """Close the elements HTML ends at a start tag `tag`."""
        s = self._styles
        if tag in _CONTEXT and s.has("table"):
            s.clear_to(_CONTEXT[tag])
        elif tag == "table":
            if s.in_table_body():
                s.close(("table",), _TABLE_SCOPE)  # a table there ends the one open
            # in quirks mode a table does not end a `p`; where the mode is not known
            # the reader ends it, as most doctypes do
            if self._quirks is not True and s.close(*_CLOSES_P) and self._quirks is None:
                self._unchecked(_MODE_WARNING)
        elif tag == "a" and self._adopt("a") and (left := s.formatting.find("a")) is not None:
            # out of scope: HTML takes it off the stack, which the reader does not follow
            del s.formatting.entries[left[0]]
            self._unchecked(_ADOPTION_WARNING)
        for names, stops in _IMPLIED.get(tag, ()):
            s.close(names, stops)
        if tag in _ENDS_CURRENT:
            s.close_current(_ENDS_CURRENT[tag])
        if tag in _ENDS_RUBY and s.in_scope("ruby"):
            s.close_while(_ENDS_RUBY[tag])

    def _open_element(self, tag: str, attrs: dict[str, str]) -> _Element | None:
        """Open `tag` with its styles, read under where it goes in. Past
        MAX_STYLE_DEPTH it is only counted (None), its styles read under the deepest
        element followed, and once one reads as hidden the rest of the page does: end
        tags there are counted, not matched, so where it ends is not known."""
        s = self._styles
        css = s.css() if tag in _TABLE_PARTS else s.insertion_css()
        if attrs.keys() & _STYLED:
            css = css.child(tag, attrs)
        if self._unpushed or len(s) >= MAX_STYLE_DEPTH:
            self._unpushed += 1
            self._unchecked(_DEPTH_WARNING)
            self._deep_hidden = self._deep_hidden or css.reason()
            return None
        return s.push(tag, css)

    def _reopen(self) -> None:
        """Open again, in order, the formatting elements listed since the last marker
        that a block closed, as HTML does before text and inline elements."""
        s = self._styles
        entries = s.formatting.entries
        closed: list[_Listed] = []
        for entry in reversed(entries):
            if entry is None or s.is_open(entry):
                break
            closed.append(entry)
        for i, entry in enumerate(reversed(closed), len(entries) - len(closed)):
            element = self._open_element(entry.tag, entry.attrs)
            if element is None:
                return
            entries[i] = entry._replace(element=element, at=len(s) - 1)

    def _adopt(self, tag: str) -> bool:
        """A formatting element's end tag, as HTML's adoption agency reads it: the one
        of its name listed since the last marker ends, with what it holds. When a block
        it holds is still open, HTML moves the block out of it, which the reader does
        not follow: the page is not checked. False when none of the name is listed."""
        s = self._styles
        found = s.formatting.find(tag)
        if found is None:
            return False
        i, entry = found
        if s.is_open(entry):
            if s.above(entry.at, _SCOPE):
                return True  # out of scope: ignored, as HTML ignores it
            if s.above(entry.at, _SPECIAL):
                self._unchecked(_ADOPTION_WARNING)
            else:
                s.close_from(entry.at)
        del s.formatting.entries[i]
        return True

    def _end(self, tag: str) -> None:
        """An end tag closes its element as HTML would, or nothing. The page's own
        end tags close nothing (text after them still sits in what is open), and
        neither does a void element's; a heading's end tag ends any heading."""
        if tag in ("body", "html") or tag in _TEXTLESS:
            return
        if self._unpushed:
            self._unpushed -= 1  # it ends an element opened past the depth followed
            return
        if tag in _FORMATTING and self._adopt(tag):
            return
        if tag == "form":
            self._end_form()
            return
        if tag in _OBJECTS:
            if self._styles.close((tag,), _SCOPE):
                self._styles.formatting.clear_to_marker()
            return
        names = _HEADING_TAGS if tag in _HEADINGS else (tag,)
        self._styles.close(names, _END_STOPS.get(tag, _SCOPE if tag in _SPECIAL else _SPECIAL))

    def _end_form(self) -> None:
        """`</form>` ends the form started, when it is open in scope, and nothing
        inside it but the elements whose end tags HTML implies."""
        s = self._styles
        started, self._form = self._form, False
        if not started or not s.in_scope("form"):
            return
        s.close_while(_IMPLIED_ENDS)
        at = s.nearest(("form",))
        if at == len(s) - 1:
            s.close_from(at)
        else:
            s.take_out(at)

    def close(self) -> None:
        """The end of the document closes whatever is still open."""
        super().close()
        self._close_table()
        self._close_open()
        self._flush_loose()

    def _close_table(self) -> None:
        """The table as one block, a row per line and its cells joined by a pipe; its
        captions and text in no cell are paragraphs before it, in order, and its
        cells' hidden passages paragraphs after it."""
        t, self._table = self._table, None
        if t is None:
            return
        self._emit_runs(t, cells=False)
        self._table_block(t)
        for row in t.rows:
            for cell in row:
                self._lift(cell)

    def _table_block(self, t: _Table) -> None:
        """The table's visible cells as its one block."""
        cells = [c for row in t.rows for c in row if c.first_line]
        texts = [[c.text() for c in row] for row in t.rows]
        if not any(any(r) for r in texts):
            return
        # A column no cell of its own fills (a spacer; a cell spanning columns fills none
        # of its own) holds nothing, and one column holds no grid: a page wrapped in a
        # table (an email) is its paragraph. Past the placing bound every cell is kept.
        grid = _grid(t, texts)
        if grid is None:
            rows = [r for r in texts if any(r)]
        else:
            own = sorted({c.start for r in grid for c in r if c.text and c.span == 1})
            rows = [
                [c.text for c in r if c.kept or _holds_own(own, c.start, c.span)]
                for r in grid
                if any(c.text for c in r)
            ]
        self.separators += sum(len(r) - 1 for r in rows)
        first, last = min(c.first_line for c in cells), max(c.last_line for c in cells)
        columns = max(len(r) for r in rows)
        shape = {"table": {"rows": len(rows), "columns": columns}} if columns > 1 else {}
        self.acc.add(
            "paragraph",
            "\n".join(" | ".join(r) for r in rows),
            Locator(line_start=first, line_end=last),
            **shape,
        )

    def _lay_out_table(self, t: _Table) -> None:
        """The table lays out a page: what it read so far is blocks, in order, and the
        cell open now goes on as any open block does."""
        self._table = None
        self._emit_runs(t, cells=True)
        self._open = t.cell

    def _emit_runs(self, t: _Table, *, cells: bool) -> None:
        """The table's captions and text in no cell as paragraphs, in order, and with
        `cells` its cells too, but the one open now."""
        for run in t.order:
            if not run.tag:
                self._loose = run
                self._flush_loose()
            elif run.tag == "caption" or (cells and run is not t.cell):
                self._open = run
                self._close_open()

    def _close_open(self) -> None:
        o, self._open = self._open, None
        if o is None:
            return
        self._add_open(o)
        self._lift(o)

    def _add_open(self, o: _Open) -> None:
        """A closed block's visible text as its block."""
        raw = "".join(o.parts)
        loc = o.span()
        if o.tag == "pre":
            if raw.strip("\n"):
                self.acc.add("code", raw.strip("\n"), loc)
            return
        text = o.text()
        if not text:
            return
        if o.tag in _HEADINGS:
            self.acc.heading(_HEADINGS[o.tag], text, loc)
        else:
            # A table's caption, which only the table opens, is a paragraph of its own.
            self.acc.add(_BLOCK_TAGS.get(o.tag, "paragraph"), text, loc)

    def open_hidden(self) -> list[str]:
        return sorted(self._hidden)

    def _unhide(self, tag: str) -> None:
        n = self._hidden.get(tag, 0)
        if n > 1:
            self._hidden[tag] = n - 1
        else:
            self._hidden.pop(tag, None)
        if set(self._hidden) <= {"head"}:
            # Closed: what it held was hidden by design. An unclosed <head> alone
            # holds no text (text ends it), so nothing counted is still unread.
            self.hidden_seen = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._initial = False
        if self._hidden.get("head") and tag not in _HEAD_CONTENT and tag != "head":
            self._unhide("head")  # an unclosed <head> ends at the first body element
        if tag in _HIDDEN:
            self._hidden[tag] = self._hidden.get(tag, 0) + 1
            return
        if self._hidden:
            return
        self._push(tag, attrs)
        if self._table is not None and self._table_start(self._table, tag, attrs):
            return
        if tag == "table":
            self._close_open()
            self._flush_loose()
            self._table = _Table()
            return
        o = self._open
        if (
            tag == "p"
            and o is not None
            and o.tag == "li"
            and (o.has_paragraphs or not o.first_line)
        ):
            # `<li><p>text</p></li>`, as most site generators write a list: the item's text.
            o.has_paragraphs = True
            o.open_paragraphs += 1
            return
        if tag in _HEADINGS or tag in _BLOCK_TAGS:
            self._close_open()
            self._flush_loose()
            self._open = _Open(tag, self.getpos()[0])
        elif tag in _CONTAINERS:
            # A container starting separates the text around it; inside an open
            # block it is counted, so its end does not close the block.
            self._flush_loose()
            if self._open is not None:
                self._open.containers += 1
                self._open.take("\n", self.getpos()[0])
        elif tag in ("br", "hr"):
            active = self._open or self._loose
            if active is not None:
                active.take("\n", self.getpos()[0])

    def _table_start(self, t: _Table, tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        """A start tag inside a table; False when it is to be read as outside one,
        because it lays the table out (`_LAYOUT`, `_PARAGRAPHS`) or ends it (`_ENDS_TABLE`)."""
        line = self.getpos()[0]
        if t.caption is not None and (t.caption_tables or tag not in _ENDS_CAPTION):
            if tag == "table":
                t.caption_tables += 1
            t.separate(tag, line)
            return True
        if t.cell is not None and (
            tag in _LAYOUT or (tag in _PARAGRAPHS and t.cell.first_line > 0)
        ):
            self._lay_out_table(t)
            return False
        if tag in _ENDS_TABLE and t.cell is None:
            self._close_table()
            return False
        if tag == "caption":
            t.open_caption(line)
        elif tag == "tr":
            t.open_row()
        elif tag in _ROW_GROUPS:
            t.end_group()
        elif tag in _CELLS:
            t.open_cell(tag, line, _span(attrs, "colspan"), _span(attrs, "rowspan"))
        else:
            t.separate(tag, line)
        return True

    def _table_end(self, t: _Table, tag: str) -> None:
        """An end tag inside a table. The end of an element the table is inside is no
        end of the table, as HTML holds the table as a scope of its own."""
        line = self.getpos()[0]
        if tag == "caption" and t.caption is None:
            pass  # no caption open: ignored, as a browser ignores it
        elif tag == "caption" and not t.caption_tables:
            t.end_cell_or_caption()
        elif t.caption is not None and (t.caption_tables or tag != "table"):
            if tag == "table":  # what a caption holds ends inside it
                t.caption_tables -= 1
            t.separate(tag, line)
        elif tag == "table":
            self._close_table()
        elif tag == "tr":
            t.end_row()
        elif tag in _ROW_GROUPS:
            t.end_group()
        elif tag in _CELLS:
            t.end_cell_or_caption()
        else:
            t.separate(tag, line)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """`<x/>`: HTML ignores the slash, so an element that is not void keeps its
        styles until its own end tag; the blocks read it as opened and closed."""
        self.handle_starttag(tag, attrs)
        if tag in _HIDDEN:
            self._unhide(tag)
        elif not self._hidden:
            self._block_end(tag)

    def handle_endtag(self, tag: str) -> None:
        self._initial = False
        if tag in _HIDDEN:
            self._unhide(tag)
            return
        if self._hidden:
            return
        self._end(tag)
        self._block_end(tag)

    def _block_end(self, tag: str) -> None:
        """An end tag's effect on the blocks."""
        if self._table is not None:
            self._table_end(self._table, tag)
            return
        if tag == "p" and self._open is not None and self._open.open_paragraphs:
            self._open.open_paragraphs -= 1
            self._open.take("\n", self.getpos()[0])
        elif self._open is not None and tag == self._open.tag:
            self._close_open()
        elif tag in _CONTAINERS and self._open is not None and self._open.containers:
            # A container inside the open block (`<li><div>a</div><div>b</div></li>`)
            # ends; the block goes on.
            self._open.containers -= 1
            self._open.take("\n", self.getpos()[0])
        elif tag in _CONTAINERS:
            self._close_open()
            self._flush_loose()

    def handle_data(self, data: str) -> None:
        self._initial = self._initial and not data.strip()
        if self._hidden == {"head": 1} and data.strip():
            self._hidden, self.hidden_seen = {}, 0  # text ends an unclosed <head>
        if self._hidden:
            if set(self._hidden) <= {"head", "title"} and "title" in self._hidden:
                self.title += data  # the page's name: no body text, but an attr
            self.hidden_seen += _visible(data)
            return
        self.seen += _visible(data)
        line = self.getpos()[0]
        # spacing in a table's own element stays there; any other text goes in where
        # the formatting elements a block closed are open again
        if not self._unpushed and (data.strip() or not self._styles.fostering()):
            self._reopen()
        # spacing alone hides nothing
        hidden = (
            (self._deep_hidden or self._styles.insertion_css().reason()) if data.strip() else ""
        )
        if self._table is not None:
            t = self._table
            # Spacing between cells or rows starts no run of text; within one it parts words.
            if data.strip() or t.cell is not None or t.caption is not None or t.loose is not None:
                t.text_target(line).take(data, line, hidden)
        elif self._open is not None:
            self._open.take(data, line, hidden)
        elif data.strip():
            if self._loose is None:
                self._loose = _Open("", line)
            self._loose.take(data, line, hidden)


def _html(text: str) -> tuple[list[Block], Coverage, dict[str, object], tuple[str, ...]]:
    """The page's blocks, their coverage, its attrs (`title`, the text of its
    `<title>`, which is no block: a page's name, not its body; `hidden_checked`,
    false where the reader could not follow its styles) and the warnings saying
    where."""
    p = _HTMLBlocks(stylesheet=_has_stylesheet(text))
    p.feed(text)
    p.close()
    title = " ".join(p.title.split())
    attrs: dict[str, object] = {"title": title} if title else {}
    attrs["hidden_checked"] = not p.unchecked
    warnings = tuple(p.unchecked)
    # The visible characters the blocks hold, of those outside hidden elements: a
    # guard against a parser change that loses text, not a measure of loss within
    # a block.
    held = sum(_visible(b.text) for b in p.acc.blocks) - p.separators
    if p.open_hidden() and p.hidden_seen:
        # A hidden element left open hides the rest of the document; a browser
        # would show some of that text, so it is counted as not read.
        tags = ", ".join(f"<{t}>" for t in p.open_hidden())
        return (
            p.acc.blocks,
            Coverage(
                "chars",
                p.seen + p.hidden_seen,
                held,
                failed=(Failure("document", f"{p.hidden_seen} characters inside unclosed {tags}"),),
            ),
            attrs,
            warnings,
        )
    return p.acc.blocks, Coverage("chars", p.seen, held), attrs, warnings


def extract_text(text: str, fmt: str) -> Artifact:
    """`fmt` is `markdown`, `html` or `text`. Coverage counts the non-blank
    lines inside a block's span or that are markup (fence and front-matter
    delimiters, thematic breaks, empty ATX headings) for Markdown and text, and
    the visible characters the blocks hold of those outside hidden elements
    for HTML (an unclosed hidden element's text counted as not read): a guard
    against a parser that drops text."""
    attrs: dict[str, object] = {}
    warnings: tuple[str, ...] = ()
    if fmt == "html":
        blocks, coverage, attrs, warnings = _html(text)
    else:
        blocks, coverage = (markdown_blocks if fmt == "markdown" else paragraph_blocks)(text)
    return Artifact(
        format=fmt,
        parser=f"loom-{fmt}",
        # HTML is read by the standard library's parser, which changes between Python
        # releases: the version names it, as SQL's names sqlglot's.
        parser_version=on_python(PARSER_VERSION) if fmt == "html" else PARSER_VERSION,
        blocks=tuple(blocks),
        coverage=coverage,
        warnings=warnings,
        attrs=attrs,
    )

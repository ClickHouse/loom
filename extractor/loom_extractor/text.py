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
`visibility:hidden`, `font-size:0`, `opacity:0` or a text colour under 1.2:1
against the nearest background its element or an ancestor sets inline (white
when the page holds no stylesheet, else unknown, and then not judged). An element
whose `role` is `tabpanel` keeps its own `hidden`, `display` and `visibility`
from hiding it (an inactive tab). Styles follow the elements as HTML nests them:
the end tags it lets a writer leave out, the scopes an end tag or an implied end
does not close across, and a slash that does not close an element that is not
void (`<div hidden/>`). Where the reader keeps an element open that a browser
might close (a table after an open `p`), text reads as hidden rather than shown.
A formatting element (`b`, `font`) that HTML opens again after a block closed it
is not followed.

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
    hex_rgb,
    inline_style,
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


# Elements that hold no text, so push no style.
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
# HTML's scopes: the open elements a search for the nearest open element of a name
# stops at, so a stray end tag or an implied end never ends a hidden element early.
# MathML's text elements are among them; SVG and template contents are not read.
_SCOPE = frozenset(
    "applet caption html table td th marquee object mi mo mn ms mtext annotation-xml".split()
)
_BUTTON_SCOPE = _SCOPE | {"button"}
_LIST_SCOPE = _SCOPE | {"ol", "ul"}
_TABLE_SCOPE = frozenset({"html", "table", "template"})
# The start tags that end an open `p`. A table ends one only in a page with a
# doctype, so it is left out: a `p` kept open errs toward hidden text.
_ENDS_P = frozenset(
    "address article aside blockquote details div dl fieldset figcaption figure footer form"
    " h1 h2 h3 h4 h5 h6 header hgroup hr main menu nav ol p pre section ul".split()
)
_GROUPS = frozenset({"thead", "tbody", "tfoot"})
_TABLE_PARTS = frozenset({"table", "caption", "tr", "td", "th", *_GROUPS})
# HTML's special elements: an inline element's end tag does not close across one.
_SPECIAL = (
    _ENDS_P
    | _TABLE_PARTS
    | _SCOPE
    | frozenset(
        "body button center colgroup dd dir dt frameset iframe li listing noembed noframes"
        " plaintext search select summary template textarea xmp".split()
    )
)
_ITEM_STOPS = _SPECIAL - {"address", "div", "p"}  # what an `li`, `dd` or `dt` does not end across
# For each start tag that ends an element HTML lets a writer leave open: the names
# it ends, and the names an open element of which, above that one, stops it.
_IMPLIED: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    **dict.fromkeys(_ENDS_P, (frozenset({"p"}), _BUTTON_SCOPE)),
    "li": (frozenset({"li"}), _ITEM_STOPS),
    **dict.fromkeys(("dd", "dt"), (frozenset({"dd", "dt"}), _ITEM_STOPS)),
    **dict.fromkeys(("td", "th"), (frozenset({"td", "th"}), _TABLE_SCOPE | {"tr"})),
    "tr": (frozenset({"tr"}), _TABLE_SCOPE),
    **dict.fromkeys(_GROUPS, (_GROUPS, _TABLE_SCOPE)),
}
# The start tags that end an `option`, only when it is the current element.
_ENDS_OPTION = frozenset({"optgroup", "option"})
# What an end tag does not close across, by its name: a table part's stops at a
# table, `</p>` at its button scope, `</li>` at its list item scope, another special
# element's at its scope (`_SCOPE`), and any other element's at a special one.
_END_STOPS = {**dict.fromkeys(_TABLE_PARTS, _TABLE_SCOPE), "p": _BUTTON_SCOPE, "li": _LIST_SCOPE}
# Every set of names a search stops at: where their open elements lie is kept.
_STOP_SETS = frozenset(
    {stops for _, stops in _IMPLIED.values()} | set(_END_STOPS.values()) | {_SCOPE, _SPECIAL}
)
# The attributes that can change whether an element's text shows.
_STYLED = frozenset({"style", "hidden", "bgcolor", "color", "role"})
MAX_STYLE_DEPTH = 1024  # not a setting: the open elements whose styles are followed
_DEPTH_WARNING = "nested past 1024 elements: hidden text was not checked below that depth"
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
# What paints text other than in its colour: a background clipped to it (gradient
# text), a fill colour, a stroke.
_CLIPS = ("background", "background-clip", "-webkit-background-clip")
_PAINTS = frozenset({"-webkit-text-fill-color", "-webkit-text-stroke", "-webkit-text-stroke-width"})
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


def _paints_text(style: dict[str, str]) -> bool:
    """Whether a style paints its text other than in its colour."""
    return not _PAINTS.isdisjoint(style) or any(
        t == "text" for k in _CLIPS for t in _TOKEN.findall(style.get(k, "").replace(",", " "))
    )


def _color_of(value: str, legacy: bool) -> Rgb | str | None:
    """A colour as `css_color` reads it; a legacy attribute (`bgcolor`, a font's
    `color`) may also spell hex without its `#`."""
    color = css_color(value)
    return hex_rgb(value) if color is None and legacy else color


@dataclass(frozen=True)
class _Css:
    """What the inline styles and attributes of an element and its ancestors say
    about whether its text shows."""

    absolute: str = ""  # hidden_attribute | display_none | opacity_zero, for the whole subtree
    invisible: bool = False  # visibility:hidden in force (a child's visibility:visible lifts it)
    zero_size: bool = False  # font-size:0 in force (a child's own absolute size lifts it)
    color: Rgb | str | None = None  # the text colour, `transparent`, or None when unknown
    background: Rgb | None = None  # the nearest known background; None when unknown
    painted: bool = False  # text painted other than in its colour, which is then not judged

    def reason(self) -> str:
        """Why text under these styles is hidden, '' when it shows."""
        if self.absolute:
            return self.absolute
        if self.invisible:
            return "visibility_hidden"
        if self.zero_size:
            return "font_size_zero"
        if not self.painted and (
            self.color == "transparent"
            or (
                isinstance(self.color, tuple)
                and self.background is not None
                and low_contrast(self.color, self.background)
            )
        ):
            return "color_matches_background"
        return ""

    def child(self, tag: str, attrs: dict[str, str]) -> _Css:
        """The styles of a child element `tag` with `attrs`, under these."""
        style = inline_style(attrs.get("style", ""))
        panel = "tabpanel" in attrs.get("role", "").lower().split()
        own = ""
        if "hidden" in attrs and attrs["hidden"].strip().lower() != "until-found" and not panel:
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
        return _Css(
            self.absolute or own,
            invisible,
            zero_size,
            self._color(style, attrs.get("color") if tag == "font" else None),
            self._background(style, attrs.get("bgcolor")),
            self.painted or _paints_text(style),
        )

    def _color(self, style: dict[str, str], font: str | None) -> Rgb | str | None:
        value, legacy = (style["color"], False) if "color" in style else (font, True)
        if value is None:
            return self.color
        color = _color_of(value, legacy)
        return self.color if color == "inherit" else color

    def _background(self, style: dict[str, str], bgcolor: str | None) -> Rgb | None:
        """The background-color, the first colour of `background`, or `bgcolor`. An
        image, a gradient or a value not read (a `background` with no colour, any
        `background-image`) leaves it unknown."""
        shorthand = _TOKEN.findall(style.get("background", ""))
        colour = next((t for t in shorthand if css_color(t) not in (None, "inherit")), None)
        image = style.get("background-image", "none") not in _NO_IMAGE
        if image or (colour is None and shorthand and " ".join(shorthand) not in _NO_IMAGE):
            return None
        for value in (style.get("background-color"), colour):
            if value is not None:
                return self._layer(css_color(value))
        return self._layer(_color_of(bgcolor, True)) if bgcolor is not None else self.background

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


class _Elements:
    """The open elements, each with its styles, as HTML nests them. Where the
    nearest open element of each name lies, and of each set of names a search
    stops at, is kept as elements open and close, so finding one walks nothing."""

    def __init__(self, root: _Css) -> None:
        self._root = root  # what text outside any element reads under
        self._open: list[_Element] = []
        self._names: dict[str, list[int]] = {}  # each open name's places, nearest last
        self._stops: dict[frozenset[str], list[int]] = {s: [] for s in _STOP_SETS}  # likewise

    def __len__(self) -> int:
        return len(self._open)

    def css(self) -> _Css:
        return self._open[-1].css if self._open else self._root

    def push(self, tag: str, css: _Css) -> None:
        at = len(self._open)
        names = self._names.setdefault(tag, [])
        places = (names, *(p for stops, p in self._stops.items() if tag in stops))
        for p in places:
            p.append(at)
        self._open.append(_Element(tag, css, places))

    def close(self, names: Iterable[str], stops: frozenset[str]) -> None:
        """Close the nearest open element of `names`, and those inside it, unless an
        open element of `stops` lies above it."""
        at = max((p[-1] for n in names if (p := self._names.get(n))), default=-1)
        stop = self._stops[stops]
        if at >= 0 and not (stop and stop[-1] > at):
            self._close_from(at)

    def close_current(self, name: str) -> None:
        """Close the current element if it is a `name`."""
        if self._open and self._open[-1].tag == name:
            self._close_from(len(self._open) - 1)

    def _close_from(self, at: int) -> None:
        """Close the open element at `at` and those inside it."""
        for element in reversed(self._open[at:]):
            for p in element.places:
                p.pop()
            if not self._names[element.tag]:
                del self._names[element.tag]
        del self._open[at:]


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
        self.overflow = False  # whether any was: its hidden text was not checked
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

    def _push(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """A start tag: the elements it ends leave the stack, and unless it is void
        it goes on with its styles. Past MAX_STYLE_DEPTH an element is only counted,
        its styles read under the deepest element followed, and once one reads as
        hidden the rest of the page does: end tags there are counted, not matched, so
        where the hidden element ends is not known."""
        if not self._unpushed:  # past the depth, what a start tag ends is not known
            if (implied := _IMPLIED.get(tag)) is not None:
                self._styles.close(*implied)
            elif tag in _ENDS_OPTION:
                self._styles.close_current("option")
        if tag in _VOID:
            return
        css = self._styles.css()
        # the first of a repeated attribute, as HTML keeps it
        named = {k: v or "" for k, v in reversed(attrs)}
        if named.keys() & _STYLED:
            css = css.child(tag, named)
        if self._unpushed or len(self._styles) >= MAX_STYLE_DEPTH:
            self._unpushed += 1
            self.overflow = True
            self._deep_hidden = self._deep_hidden or css.reason()
        else:
            self._styles.push(tag, css)

    def _end(self, tag: str) -> None:
        """An end tag closes its element as HTML would, or nothing. The page's own
        end tags close nothing (text after them still sits in what is open), and
        neither does a void element's."""
        if tag in ("body", "html") or tag in _VOID:
            return
        if self._unpushed:
            self._unpushed -= 1  # it ends an element opened past the depth followed
            return
        self._styles.close((tag,), _END_STOPS.get(tag, _SCOPE if tag in _SPECIAL else _SPECIAL))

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
        if self._hidden == {"head": 1} and data.strip():
            self._hidden, self.hidden_seen = {}, 0  # text ends an unclosed <head>
        if self._hidden:
            if set(self._hidden) <= {"head", "title"} and "title" in self._hidden:
                self.title += data  # the page's name: no body text, but an attr
            self.hidden_seen += _visible(data)
            return
        self.seen += _visible(data)
        line = self.getpos()[0]
        # spacing alone hides nothing
        hidden = (self._deep_hidden or self._styles.css().reason()) if data.strip() else ""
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


def _html(text: str) -> tuple[list[Block], Coverage, dict[str, object]]:
    """The page's blocks, their coverage, and its attrs (`title`, the text of its
    `<title>`, which is no block: a page's name, not its body; `hidden_checked`,
    false when it nests past the elements whose styles are followed)."""
    p = _HTMLBlocks(stylesheet=_has_stylesheet(text))
    p.feed(text)
    p.close()
    title = " ".join(p.title.split())
    attrs: dict[str, object] = {"title": title} if title else {}
    attrs["hidden_checked"] = not p.overflow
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
        )
    return p.acc.blocks, Coverage("chars", p.seen, held), attrs


def extract_text(text: str, fmt: str) -> Artifact:
    """`fmt` is `markdown`, `html` or `text`. Coverage counts the non-blank
    lines inside a block's span or that are markup (fence and front-matter
    delimiters, thematic breaks, empty ATX headings) for Markdown and text, and
    the visible characters the blocks hold of those outside hidden elements
    for HTML (an unclosed hidden element's text counted as not read): a guard
    against a parser that drops text."""
    attrs: dict[str, object] = {}
    if fmt == "html":
        blocks, coverage, attrs = _html(text)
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
        warnings=() if attrs.get("hidden_checked", True) else (_DEPTH_WARNING,),
        attrs=attrs,
    )

"""An HTML page as Markdown text, read with the standard library's parser.

The text is that of the page's `<main>` elements, of its `<article>` elements when it
has no `<main>`, and of its body otherwise. Scripts, styles, navigation, page headers
and footers, asides, forms, images, drawings and embedded frames, media and objects
leave no text. Headings, list items, code blocks, tables and link texts stay; an address
a link points to does not. A list inside a list is indented two spaces a level. A code
block is fenced, with the language a `language-<name>` class of its `<pre>` or `<code>`
names. A table is a GFM table whose first row is its header. A cell holds one line, so
inside it a paragraph, a line break, a list and a heading read as a space, and a table
inside a cell reads as its text. A code block inside a row, and a `<main>` or `<article>`
anywhere inside a table, make the table the page's layout: each row read before it is a
line of its cells' texts, and from there on the table is read as blocks. A code block
that opens in a row and holds two or more lines of one number each, each one more than
the one before, is the line numbers a highlighter writes beside its code when the next
code block follows it in that row with nothing read between, and then leaves no text.
As in a browser, the end of a region read inside a table it began outside of closes
nothing, and the end of the layout table cell a region began in closes it. Text inside
a table but in no row is read as outside it, before the table.

What the text leaves out is counted by kind (`DROPPED_KINDS`): each element above that
leaves no text, and each table inside a table cell read as the cell's text
(`table_in_cell`). An element inside one already left out, and one in the page's head,
is not counted, nor is one outside the region the text is taken from.
"""

from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from typing import NamedTuple

# Elements whose content is no text of the page.
_DROPPED = frozenset(
    {
        "script",
        "style",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "iframe",
        "video",
        "audio",
        "svg",
        "canvas",
        "object",
    }
)
# Elements without content that the text leaves out.
_VOID_DROPPED = frozenset({"img", "embed"})
# Every kind a conversion counts. The commit op refuses any other: a kind joins the
# server's set a release before the converter counts it, so no server of a rolling
# upgrade refuses a commit of a worker one release ahead.
DROPPED_KINDS = _DROPPED | _VOID_DROPPED | {"table_in_cell"}
# The elements a page's own text is taken from, the first that the page has.
_REGIONS = ("main", "article")
_HEADINGS = {f"h{level}": level for level in range(1, 7)}
# Elements that start and end a block of text.
_BLOCKS = frozenset(
    {
        "address",
        "blockquote",
        "body",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "hr",
        "p",
        "section",
        "summary",
    }
)
# Elements that read as a space inside a table row: a GFM cell is one line.
_IN_ROW = _BLOCKS.union(_HEADINGS, ("br", "li", "ol", "td", "th", "tr", "ul"))
# Elements whose start or end tag ends the row a column of line numbers must share with
# its code, or fixes a region's bounds in the lines that column would be removed from.
_ROW_BOUNDS = frozenset({"table", "tr", *_REGIONS})
_BACKTICKS = re.compile(r"`+")
# A code block's language, from a class of its `<pre>` or of the `<code>` inside it.
_LANGUAGE = re.compile(r"language-([A-Za-z0-9_+-]{1,32})")
# The first of a column of line numbers; a run of ten digits or more is none.
_LINE_NUMBER = re.compile(r"[0-9]{1,9}")
# The deepest indent of a list item, in lists around it. An item below it reads as one
# at this depth, so the text grows with the page and not with the square of its depth.
_MAX_INDENT = 8


class Converted(NamedTuple):
    """A page's title, '' when it has none, its text, and how many elements of each kind
    in `DROPPED_KINDS` the text left out, as `(kind, count)` pairs in order of kind, a
    kind it left none of absent."""

    title: str
    text: str
    dropped: tuple[tuple[str, int], ...]


def _language_of(attrs: list[tuple[str, str | None]]) -> str:
    """The language a `language-<name>` class names, '' for none."""
    for name, value in attrs:
        if name == "class" and value:
            for word in value.split():
                if match := _LANGUAGE.fullmatch(word):
                    return match.group(1)
    return ""


def _line_numbers(code: str) -> bool:
    """Whether the code block `code` reads as a column of line numbers: two or more
    lines of one number each, each one more than the line before. One number alone is
    as likely a table's value."""
    lines = [line.strip() for line in code.strip().splitlines()]
    if len(lines) < 2 or not _LINE_NUMBER.fullmatch(lines[0]):
        return False
    return all(line == str(number) for number, line in enumerate(lines, int(lines[0])))


def _table(rows: list[list[str]]) -> list[str]:
    """`rows` as the lines of a GFM table: the first row is its header, as wide as the
    widest row, so no cell is past the header's last. A shorter row is not filled: GFM
    reads its missing cells as empty."""
    width = max(map(len, rows))
    header = rows[0] + [""] * (width - len(rows[0]))
    return [_row(header), "|" + " --- |" * width, *map(_row, rows[1:])]


def _row(cells: list[str]) -> str:
    """A row of a GFM table, a `|` in a cell escaped."""
    return "|" + "".join(" " + cell.replace("|", r"\|") + " |" if cell else " |" for cell in cells)


class _Converter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        # Finished lines; '' stands between two blocks, a code block is one entry and a
        # table one entry a line.
        self._lines: list[str] = []
        # The text of the line or the table cell being read, and what that line starts
        # with.
        self._inline: list[str] = []
        self._prefix = ""
        # How many elements whose content is left out are open.
        self._skipped = 0
        self._in_head = self._in_body = False
        # The text of the open `<title>`, and of the open `<pre>` with its language and
        # whether it began in a table row.
        self._title: list[str] | None = None
        self._pre: list[str] | None = None
        self._language = ""
        self._pre_in_row = False
        # Where in `_lines` the last code block begins while it may be a highlighter's
        # line numbers: it opened in a table row and reads as a column of them.
        self._numbers_at: int | None = None
        # One number an open list: the last item's for an ordered list, -1 otherwise.
        self._lists: list[int] = []
        # How many tables are open; the rows of the outermost, its open row's cells (None
        # in no row) and whether that row has a cell open, whose text is `_inline`.
        self._tables = 0
        self._rows: list[list[str]] = []
        self._cells: list[str] | None = None
        self._in_cell = False
        # How many open tables are read as the page's layout.
        self._layout = 0
        # What the text left out, by kind: on the page, and while each region was open.
        self._dropped: Counter[str] = Counter()
        self._dropped_in: dict[str, Counter[str]] = {name: Counter() for name in _REGIONS}
        # Per region: the layout tables open around each open one, innermost last, where
        # the outermost began, and the line ranges of those that closed.
        self._open: dict[str, list[int]] = {name: [] for name in _REGIONS}
        self._began = dict.fromkeys(_REGIONS, 0)
        self._ranges: dict[str, list[tuple[int, int]]] = {name: [] for name in _REGIONS}

    def _flush(self) -> None:
        """End the line being read."""
        text = self._take_inline()
        if text:
            self._lines.append(self._prefix + text)
            self._prefix = ""

    def _break(self) -> None:
        """End the block being read."""
        self._flush()
        if self._lines and self._lines[-1]:
            self._lines.append("")

    def _drop(self, kind: str) -> None:
        """Count an element of `kind` the text leaves out: on the page and in each region
        open around it. One inside an element already left out, or in the head, is not
        counted."""
        if self._skipped or self._in_head:
            return
        self._dropped[kind] += 1
        for name in _REGIONS:
            if self._open[name]:
                self._dropped_in[name][kind] += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_DROPPED:
            self._drop(tag)
            return
        if tag in _DROPPED:
            self._drop(tag)
            self._skipped += 1
        if self._skipped:
            return
        if tag == "body":
            self._in_head, self._in_body = False, True
        elif tag == "head":
            self._in_head = True
        elif tag == "title" and not self._in_body and not self.title:
            self._title = []
        if self._in_head:
            return
        if tag in _ROW_BOUNDS:
            self._numbers_at = None
        if self._pre is not None:
            # A code block is its text as written: inside it a line break is the one
            # element read.
            if tag == "br":
                self._pre.append("\n")
            elif tag == "code" and not self._language:
                self._language = _language_of(attrs)
        elif tag == "table":
            if self._cells is not None:
                # A cell holds one line: a table inside one is read as its text.
                self._inline.append(" ")
            else:
                self._break()
            self._tables += 1
        elif self._tables == 1 and tag == "tr":
            self._start_row()
        elif self._tables == 1 and tag in ("td", "th"):
            if self._cells is None:
                self._start_row()
            elif self._in_cell:
                self._cells.append(self._take_inline())
            self._in_cell = True
        elif tag in _REGIONS:
            if self._tables:
                # The page's own text is no part of a table: the table around it is the
                # page's layout.
                self._unfold()
            self._break()
            if not self._open[tag]:
                self._began[tag] = len(self._lines)
            self._open[tag].append(self._layout)
        elif tag == "pre":
            self._start_pre(attrs)
        elif self._cells is not None:
            # A list in a cell writes no marker but keeps its place, so a code block
            # that makes the table the page's layout leaves its later items numbered on.
            if tag in ("ul", "ol"):
                self._lists.append(0 if tag == "ol" else -1)
            elif tag == "li" and self._lists and self._lists[-1] >= 0:
                self._lists[-1] += 1
            if tag in _IN_ROW:
                self._inline.append(" ")
        elif tag in _HEADINGS:
            self._break()
            self._prefix = "#" * _HEADINGS[tag] + " "
        elif tag in ("ul", "ol"):
            self._flush()
            self._lists.append(0 if tag == "ol" else -1)
        elif tag == "li":
            self._item()
        elif tag == "br":
            self._flush()
        elif tag in ("td", "th", "tr"):
            # A cell or a row of a layout table, or of no table, ends the cell before it.
            # A cell's text is apart from the one before it, and a row is a block.
            self._end_layout_cell()
            if tag == "tr":
                self._break()
            else:
                self._inline.append(" ")
        elif tag in _BLOCKS:
            self._break()

    def _start_pre(self, attrs: list[tuple[str, str | None]]) -> None:
        """Start a code block. A GFM cell is one line, which a code block is not: one in
        a table row makes the table around it the page's layout."""
        self._pre_in_row = self._cells is not None
        if self._pre_in_row:
            self._unfold()
        self._break()
        if self._numbers_at == len(self._lines) - 2:
            # The code block before this one, in its row with nothing read between, is
            # the line numbers a highlighter writes beside its code.
            del self._lines[-2:]
        self._numbers_at = None
        self._pre = []
        self._language = _language_of(attrs)

    def _item(self) -> None:
        """Start a list item: a dash, or its number in an ordered list."""
        self._flush()
        indent = "  " * min(max(0, len(self._lists) - 1), _MAX_INDENT)
        if self._lists and self._lists[-1] >= 0:
            self._lists[-1] += 1
            self._prefix = f"{indent}{self._lists[-1]}. "
        else:
            self._prefix = indent + "- "

    def _take_inline(self) -> str:
        """The text of the line or the cell being read, as one line, taken from it."""
        text = " ".join("".join(self._inline).split())
        self._inline.clear()
        return text

    def _start_row(self) -> None:
        """Start a row of the outermost table, ending the one before. Text read outside a
        row is a block of its own before the table."""
        self._end_row()
        self._break()
        self._cells, self._in_cell = [], False

    def _end_row(self) -> None:
        """End the open row; one whose every cell is empty adds nothing."""
        if self._cells is None:
            return
        text = self._take_inline()
        if self._in_cell or text:
            self._cells.append(text)
        if any(self._cells):
            self._rows.append(self._cells)
        self._cells, self._in_cell = None, False

    def _unfold(self) -> None:
        """Read the open tables as the page's layout from here on: each row read so far
        is a line of its cells' texts, and what follows is read as outside a table."""
        self._end_row()
        self._break()
        for row in self._rows:
            self._lines += [" ".join(filter(None, row)), ""]
        self._layout += self._tables
        self._tables, self._rows = 0, []

    def _end_layout_cell(self) -> None:
        """End the open cell of the innermost table read as the page's layout: as in a
        browser, each region that began in the cell ends with it."""
        if self._layout and not self._tables:
            for name in _REGIONS:
                while self._open[name] and self._open[name][-1] == self._layout:
                    self._close(name)

    def _end_table(self) -> None:
        """End the open table: the outermost one's rows are written as a GFM table, and
        one inside a cell is counted, read as the cell's text."""
        if self._tables > 1:
            if self._cells is not None:
                self._drop("table_in_cell")
            self._tables -= 1
            self._inline.append(" ")
            return
        self._end_row()
        self._break()
        self._tables = 0
        if self._rows:
            self._lines += [*_table(self._rows), ""]
            self._rows = []

    def handle_endtag(self, tag: str) -> None:
        if tag in _DROPPED:
            self._skipped = max(0, self._skipped - 1)
            return
        if self._skipped:
            return
        if tag in _ROW_BOUNDS:
            self._numbers_at = None
        if tag == "title" and self._title is not None:
            self.title = " ".join("".join(self._title).split())
            self._title = None
        elif tag == "head":
            self._in_head = False
        elif self._pre is not None:
            if tag == "pre":
                code = "".join(self._pre)
                # A highlighter writes a code block's line numbers as one in the row
                # beside it: the next code block shows whether this is that column.
                if self._pre_in_row and _line_numbers(code):
                    self._numbers_at = len(self._lines)
                self._code(code)
                self._pre = None
        elif tag == "table":
            if self._tables:
                self._end_table()
            else:
                # A table read as the page's layout ends its last cell and that cell's
                # block.
                self._end_layout_cell()
                self._break()
                self._layout = max(0, self._layout - 1)
        elif tag in _REGIONS:
            # A region that opens inside a table unfolds it, so the end of one closes it
            # only where the open tables are the layout tables it began in: a browser
            # reads its end inside a table it began outside of as none.
            if self._open[tag] and self._open[tag][-1] == self._tables + self._layout:
                self._close(tag)
        elif self._tables == 1 and tag == "tr":
            self._end_row()
        elif self._cells is not None:
            if tag in ("ul", "ol") and self._lists:
                self._lists.pop()
            if tag in _IN_ROW:
                self._inline.append(" ")
        elif tag in ("ul", "ol"):
            self._flush()
            self._prefix = ""
            if self._lists:
                self._lists.pop()
            if not self._lists:
                self._break()
        elif tag in ("td", "th", "tr"):
            # The end of a cell or a row of a layout table, or of no table.
            self._end_layout_cell()
            if tag == "tr":
                self._flush()
                self._prefix = ""
        elif tag == "li":
            self._flush()
            self._prefix = ""
        elif tag in _HEADINGS or tag in _BLOCKS:
            self._break()
            self._prefix = ""

    def _close(self, tag: str) -> None:
        """End the innermost open region `tag`; the end of the outermost ends its range."""
        self._break()
        self._open[tag].pop()
        if not self._open[tag]:
            self._ranges[tag].append((self._began[tag], len(self._lines)))

    def _code(self, code: str) -> None:
        """A code block as written, inside a fence longer than any run of backticks in it,
        with its language when it names one."""
        code = code.strip("\n")
        if code.strip():
            longest = max(map(len, _BACKTICKS.findall(code)), default=0)
            fence = "`" * max(3, longest + 1)
            self._lines += [f"{fence}{self._language}\n{code}\n{fence}", ""]

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title.append(data)
        elif self._skipped or self._in_head:
            return
        elif self._pre is not None:
            self._pre.append(data)
        else:
            self._inline.append(data)

    def converted(self) -> Converted:
        """The page read so far: the text of the first region the page has, else all of
        it, and what that text left out. A table the page never closed ends here."""
        while self._tables:
            self._end_table()
        self._break()
        ranges, dropped = [(0, len(self._lines))], self._dropped
        for name in _REGIONS:
            closed = list(self._ranges[name])
            if self._open[name]:
                # A region the page never closed runs to its end.
                closed.append((self._began[name], len(self._lines)))
            if closed:
                ranges, dropped = closed, self._dropped_in[name]
                break
        kept: list[str] = []
        for start, end in ranges:
            for line in [*self._lines[start:end], ""]:
                if line or (kept and kept[-1]):
                    kept.append(line)
        return Converted(self.title, "\n".join(kept).strip("\n"), tuple(sorted(dropped.items())))


def to_markdown(html: str) -> Converted:
    """The title, the text and the dropped elements of the page `html`."""
    converter = _Converter()
    converter.feed(html)
    converter.close()
    return converter.converted()

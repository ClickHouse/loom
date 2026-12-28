"""Links, heading anchors and angle brackets of a Markdown page, as GitHub and the docs
site render them."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

from markdown_it import MarkdownIt

from scripts.codegen.common import CODE_SPAN

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)
_COMMONMARK = MarkdownIt("commonmark")
# The HTML elements a page under docs/ writes. Any other name after `<` is a placeholder.
HTML_ELEMENTS = ("a", "br", "div", "script")
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_MARKUP = rf"<!--.*?-->|</?(?:{'|'.join(HTML_ELEMENTS)})(?:\s[^<>]*)?/?>"
_BARE = r"(?P<bare><(?!\s)(?:[A-Za-z][^<>\n]*>|[^\s<]*))"
# An HTML block is raw text: a comment and a tag of `HTML_ELEMENTS` pass.
_IN_HTML = re.compile(rf"{_MARKUP}|{_BARE}", re.DOTALL)
# A paragraph or a cell is Markdown: a backslash escape, a code span and an autolink of a
# web or mail address pass too. Any other autolink shows as a dead link with no brackets.
_IN_TEXT = re.compile(
    rf"\\[!-/:-@\[-`{{-~]|{CODE_SPAN}|{_MARKUP}"
    rf"|<https?://[^\s<>]*>|<(?:mailto:)?[\w.+-]+@[\w.-]+>|{_BARE}",
    re.DOTALL,
)
# Only the blocks are parsed: the scan reads the text of each one as it is written.
_BLOCKS = MarkdownIt("commonmark").enable("table")
_BLOCKS.core.ruler.disable("inline")
_CELL_END = re.compile(r"(?<!\\)\|")


def slug(heading: str) -> str:
    text = re.sub(r"<[^>]+>", "", heading).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for h in HEADING.findall(FENCE.sub("", path.read_text())):
        base = slug(h)
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.add(base if n == 0 else f"{base}-{n}")
    return out


def links(path: Path) -> list[str]:
    return LINK.findall(FENCE.sub("", path.read_text()))


def prose(page: str) -> str:
    """A page's words outside its fences and code spans, on one line."""
    return " ".join(re.sub(CODE_SPAN, "`", FENCE.sub("", page), flags=re.DOTALL).split())


def rendered(heading: str) -> str:
    """A heading's text as the docs site renders it: the text of its inline CommonMark."""
    tokens = _COMMONMARK.parseInline(heading)[0].children or []
    return "".join(t.content for t in tokens if t.type in ("text", "code_inline")).strip()


def site_ids(headings: list[tuple[int, str]]) -> list[str | None]:
    """The ids the docs site gives a page's headings, each given in page order as its level
    and Markdown text. The page title, a first level-one heading, gets none: Blume's codemod
    (`takeH1`, run by docs/scripts/prepare-content.mjs) lifts a page's leading H1 into its
    frontmatter. The page's first run of numbered level-two headings are steps, each id'd
    from its Markdown (`procedureHeadingId` in docs/scripts/prepare-content.mjs). Any other
    heading gets github-slugger's id of its rendered text, a repeat numbered."""
    ids: list[str | None] = []
    seen: dict[str, int] = {}
    steps = "before"
    for i, (level, text) in enumerate(headings):
        if i == 0 and level == 1:
            ids.append(None)
            continue
        step = re.fullmatch(r"(\d+)\. (.+)", text) if level == 2 else None
        if level == 2:
            if steps == "before" and step:
                steps = "in"
            elif steps == "in" and not step:
                steps = "after"
        if step and steps == "in":
            words = re.sub(r"[^\w\s-]|_", "", f"{step[1]}-{step[2]}".lower()).strip()
            ids.append(re.sub(r"\s+", "-", words))
            continue
        base = site = re.sub(r"[^\w\- ]", "", rendered(text).lower()).replace(" ", "-")
        while site in seen:
            seen[base] += 1
            site = f"{base}-{seen[base]}"
        seen[site] = 0
        ids.append(site)
    return ids


def _runs(page: str) -> Iterator[tuple[int, str, re.Pattern[str]]]:
    """Each run of a page's text outside its fences: the number of lines above it, the text
    as it is written and the scan that reads it. A table row is read from its source line,
    cell by cell: the parser keeps no cell past the header's columns, and MDX reads them all."""
    lines = page.split("\n")
    table = False
    for block in _BLOCKS.parse(page):
        table = block.type == "table_open" or (table and block.type != "table_close")
        if block.map is None:
            continue
        if block.type == "tr_open":
            for cell in _CELL_END.split(lines[block.map[0]]):
                yield block.map[0], cell, _IN_TEXT
        elif block.type == "html_block":
            yield block.map[0], block.content, _IN_HTML
        elif block.type == "code_block" or (block.type == "inline" and not table):
            yield block.map[0], block.content, _IN_TEXT


def bare_angles(text: str) -> list[tuple[int, str]]:
    """Each bare `<` of a Markdown page, with its line and the token it starts. Outside a
    fence, a code span and a leading front matter block, a `<` is followed by white space,
    is escaped (`\\<`, `&lt;`), or starts an HTML comment, a tag of one of `HTML_ELEMENTS`
    or an autolink of a web or mail address. Any other is bare, a placeholder or a
    comparison: a browser reads `<name>` as an element and shows nothing, and the docs site
    stops its build at one on a page it compiles as MDX. Each paragraph, heading and cell is
    read as written, so a link's text and an image's label are read with it. Indented code
    is read as a paragraph, which it is to MDX."""
    page = _FRONT_MATTER.sub(lambda front: "\n" * front[0].count("\n"), text)
    return [
        (above + run.count("\n", 0, angle.start()) + 1, angle["bare"])
        for above, run, scan in _runs(page)
        for angle in scan.finditer(run)
        if angle["bare"]
    ]

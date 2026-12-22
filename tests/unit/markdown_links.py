"""Links, heading anchors and angle brackets of a Markdown page, as GitHub and the docs
site render them."""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import zip_longest
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.token import Token

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)
_COMMONMARK = MarkdownIt("commonmark")
# The HTML elements a page under docs/ writes. Any other name after `<` is a placeholder.
HTML_ELEMENTS = frozenset({"a", "br", "div", "script"})
_FRONT_MATTER = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)
_ANGLE = re.compile(r"(<!--.*?-->)|<(?!\s)(?:[A-Za-z][^<>\n]*>|\S*)", re.DOTALL)
_TAG = re.compile(r"</?([^\s/>]*)")
_PROSE = MarkdownIt("commonmark").enable("table")
# Unjoined, an escaped `<` (`\<` or `&lt;`) stays a token apart from the text around it.
_PROSE.core.ruler.disable("text_join")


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


def _runs(block: Token) -> Iterator[tuple[int, str, bool]]:
    """Each run of an inline block's text outside code: its offset in the block's source,
    its text (closed by the line break that follows it) and whether it is an HTML tag."""
    at = 0
    leaves = [leaf for child in block.children or [] for leaf in (child.children or [child])]
    for leaf, after in zip_longest(leaves, leaves[1:]):
        if leaf.type == "code_inline":
            ticks = rf"(?<!`){leaf.markup}(?!`)"
            span = re.compile(f"{ticks}.*?{ticks}", re.DOTALL).search(block.content, at)
            at = span.end() if span else at
        elif leaf.type in ("text", "html_inline"):
            start = block.content.find(leaf.content, at)
            at = start + len(leaf.content)
            broken = after is not None and after.type in ("softbreak", "hardbreak")
            yield start, leaf.content + "\n" * broken, leaf.type == "html_inline"


def bare_angles(text: str) -> list[tuple[int, str]]:
    """Each bare `<` of a Markdown page, with its line and the token it starts. Outside
    code (a fence, indented code, a code span) and a leading front matter block, a `<` is
    followed by white space, or starts an HTML comment, an autolink or a tag of one of
    `HTML_ELEMENTS`; an escaped one (`\\<`, `&lt;`) is text. Any other is bare, a placeholder
    or a comparison: a browser reads `<name>` as an element and shows nothing, and the docs
    site stops its build at one on a page it compiles as MDX."""
    page = _FRONT_MATTER.sub(lambda front: "\n" * front[0].count("\n"), text)
    found: list[tuple[int, str]] = []
    for block in _PROSE.parse(page):
        if block.type == "html_block":
            runs = [(0, block.content, True)]
        elif block.type == "inline":
            runs = list(_runs(block))
        else:
            continue
        for start, run, html in runs:
            for angle in _ANGLE.finditer(run):
                tag = _TAG.match(angle[0]) if html else None
                if angle[1] or (tag and tag[1] in HTML_ELEMENTS):
                    continue
                above = block.content.count("\n", 0, start + angle.start())
                found.append(((block.map or [0])[0] + above + 1, angle[0]))
    return found

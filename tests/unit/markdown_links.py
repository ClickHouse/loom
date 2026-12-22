"""Links, heading anchors and tags of a Markdown page, as GitHub and the docs site read them."""

from __future__ import annotations

import re
from pathlib import Path

from markdown_it import MarkdownIt
from markdown_it.rules_block import StateBlock
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)
_COMMONMARK = MarkdownIt("commonmark")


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


_NAME = r"[A-Za-z_$][\w$.:-]*"
# A tag MDX pairs: a name and attributes with quoted values, closed by `/>` or a closing tag.
_ELEMENT = re.compile(
    rf"""<(?P<open>{_NAME})(?:\s+{_NAME}(?:\s*=\s*(?:"[^"]*"|'[^']*'))?)*\s*(?P<closed>/)?>"""
    rf"|</(?P<close>{_NAME})\s*>"
)
# What a `<` starts: a comment, a tag through its `>`, else the text up to a `>` or a space.
# What a `{` starts: an expression through its `}` on the line, else the brace alone.
_TAG = re.compile(
    rf"""<!--.*?-->|</?{_NAME}(?:"[^"]*"|'[^']*'|[^<>"'])*>|<(?!\s)(?:[^<>\n]*>|[^\s<>]*)"""
    r"|\{[^{}\n]*\}|\{",
    re.S,
)
# A line MDX reads as a block of its own, which ends a paragraph and any code span in it:
# tags alone, a directive, a footnote definition, an expression.
_OWN_BLOCK = re.compile(
    rf"(?:(?:{_ELEMENT.pattern})\s*)+|:{{2,}}[^\s:].*|\[\^[^\]]+\]:.*|\{{.*\}}\s*"
)
_STEP = re.compile(r" {0,3}## \d+\. .")
_MERMAID = re.compile(r" *(?:`{3,}|~{3,}) *mermaid\b")
_ADMONITION = re.compile(r'^ *!!! ?[\w-]+(?: +[\w-]+)*(?: +".*")? *$', re.MULTILINE)
# A page with no such line stays Markdown, which spares parsing it.
_MDX_ONLY = re.compile(
    rf"^(?:{_STEP.pattern}|{_MERMAID.pattern})|{_ADMONITION.pattern}", re.MULTILINE
)
# What Blume's codemod rewrites on a page it compiles as MDX (`rewriteForMdx`): a comment, an
# http autolink and a void element, which it closes.
_REWRITTEN = re.compile(
    r"<!--.*-->|<https?://[^>\s]+>|<(?:br|hr|img|input)(?:[ \t][^>\n]*?)?[ \t]*(?<!/)>", re.S
)
# What `escapeMdxPlaceholders` in docs/scripts/prepare-content.mjs escapes.
_PLACEHOLDER = re.compile(r"<[A-Z][A-Z0-9_-]*>")
# What `prepareContent` there replaces as written, on any page.
_REPLACED = ("({name, value})", "({name, clear: true})", "SQL <-> C++")
_SCOPES = {"list_item_open": 1, "blockquote_open": 1, "list_item_close": -1, "blockquote_close": -1}


def _tag(state: StateInline, silent: bool) -> bool:
    """An inline rule: what a `<` or a `{` starts, kept with its offset in the block."""
    found = _TAG.match(state.src, state.pos, state.posMax)
    if not found:
        return False
    if not silent:
        token = state.push("tag", "", 0)
        token.content, token.meta = found[0], {"at": state.pos}
    state.pos = found.end()
    return True


def _own_block(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """A block rule: a line that is a block of its own, whose tags pair across blocks."""
    line = state.src[state.bMarks[start] + state.tShift[start] : state.eMarks[start]]
    if not _OWN_BLOCK.fullmatch(line):
        return False
    if not silent:
        token = state.push("inline", "", 0)
        token.content, token.map, token.children, token.info = line, [start, start + 1], [], "own"
    state.line = start + 1
    return True


# Markdown as MDX reads it: no raw HTML, no autolink and no indented code, so a `<` or a `{`
# outside a fence, a code span, an escape and a link's destination reaches `_tag`.
_MDX = MarkdownIt("commonmark").enable("table")
_MDX.disable(["code", "html_block", "html_inline", "autolink"])
_MDX.inline.ruler.push("tag", _tag)
_MDX.block.ruler.before(
    "paragraph", "own_block", _own_block, {"alt": ["paragraph", "reference", "blockquote", "list"]}
)


def _rewritten(tag: str, line: str, col: int, steps: bool) -> bool:
    """Whether the site's preparation rewrites `tag`, at `col` of `line`, before the compile.
    It masks code one line at a time, so a tag it takes for code stays as written."""

    def prose(span: str) -> bool:
        return re.sub(span, lambda code: " " * len(code[0]), line)[col] == "<"

    if any(
        tag in text and line[max(col - text.index(tag), 0) :].startswith(text) for text in _REPLACED
    ):
        return True
    if _PLACEHOLDER.fullmatch(tag):
        return steps and prose(r"`[^`]*`")
    after_parenthesis = tag.startswith("<http") and line[col - 1 : col] == "("
    return bool(_REWRITTEN.fullmatch(tag)) and prose(r"`+[^`]*`+") and not after_parenthesis


def _unpaired(tags: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Of the tags that must pair with each other, those MDX stops at: one it cannot read,
    an expression, a closing tag that closes nothing and an element left open."""
    opened: list[tuple[int, str, str]] = []
    stops = []
    for line, tag in tags:
        element = _ELEMENT.fullmatch(tag)
        if not element:
            stops.append((line, tag))
        elif element["close"] and opened and opened[-1][2] == element["close"]:
            opened.pop()
        elif element["close"]:
            stops.append((line, tag))
        elif not element["closed"]:
            opened.append((line, tag, element["open"]))
    return stops + [(line, tag) for line, tag, _ in opened]


def _tags(block: Token, lines: list[str], steps: bool) -> list[tuple[int, str]]:
    """The tags of one block that reach the compile as written, each with its line."""
    tags = []
    for tag in block.children or []:
        if tag.type != "tag":
            continue
        at = tag.meta["at"]
        row = block.content.count("\n", 0, at)
        col = at - block.content.rfind("\n", 0, at) - 1
        # A `<` that ends a table cell has a space after it in the page: MDX reads it as text.
        spaced = tag.content == "<" and at + 1 == len(block.content)
        spaced = spaced and not lines[block.map[0] + row].endswith("<")
        if not (spaced or _rewritten(tag.content, block.content.split("\n")[row], col, steps)):
            tags.append((block.map[0] + row + 1, tag.content))
    return tags


def uncompiled_tags(page: Path, landing: bool = False) -> list[tuple[int, str]]:
    """The tags and `{` expressions, each with its line, that stop the docs site's build of
    a page.

    The site compiles a page as MDX in three cases, and any other page stays Markdown and
    has none:

    - the landing page (`prepareLandingSearch` in docs/scripts/prepare-content.mjs);
    - a page with numbered `## N.` steps (`procedureMdx` there);
    - a page Blume's codemod renames, for a Mermaid diagram or an admonition.

    MDX reads a `<` that no space follows as the start of a tag, and a `{` as the start of
    a JavaScript expression. An element closes in the paragraph that opens it, or opens and
    closes on lines of their own in one list item or quote. An expression fails the parse,
    or names nothing defined and the page throws when the build renders it.

    Before the compile the site rewrites:

    - an uppercase placeholder, on the landing page and a page with steps only
      (`escapeMdxPlaceholders` in prepare-content.mjs);
    - the texts `prepareContent` there replaces as written (`_REPLACED`);
    - a comment, an http autolink and a one-line void element (`rewriteForMdx` in the
      codemod).

    The first and the last mask code one line at a time, so they leave as written a tag
    that follows a code span which wraps. A change to any function named here changes what
    this must read. The reading is stricter than the site's in forms no page uses:

    - a tag or a brace inside `$$` math, or in a directive's label or attributes, which
      the site reads as that syntax, and an attribute list (`{#id}`), which the codemod
      rewrites;
    - an expression that names nothing (`{1}`, `{"text"}`, `{/* a comment */}`), which the
      site evaluates, and a tag whose attribute is an expression;
    - an opening tag written over several lines, and a tag with spaces inside its
      brackets (`</ b>`) or none between its attributes;
    - an element across table cells, and a closing tag on a quote's lazy line or on a
      tab-indented line.

    Two forms that stop the build are not read: a closed element whose name is a
    component's (an uppercase first letter, `_`, `$` or a dot) and that the site does not
    provide, and a paragraph that starts with `import ` or `export `, which MDX reads as
    module syntax."""
    text = page.read_text()
    if not (landing or _MDX_ONLY.search(text)):
        return []
    lines = text.split("\n")
    blocks = _MDX.parse(text)
    # `procedureMdx` reads CommonMark, where a heading inside an HTML block is none.
    steps = landing or any(
        t.type == "heading_open" and t.level == 0 and _STEP.match(lines[t.map[0]])
        for t in _COMMONMARK.parse(text)
    )
    renamed = any(
        (t.type == "fence" and _MERMAID.match(lines[t.map[0]]))
        or (t.type == "inline" and any(map(_ADMONITION.match, lines[slice(*t.map)])))
        for t in blocks
    )
    if not (steps or renamed):
        return []
    # Tags on lines of their own pair inside the list item or quote that holds them.
    own: list[list[tuple[int, str]]] = [[]]
    stops: list[tuple[int, str]] = []
    for block in blocks:
        scope = _SCOPES.get(block.type, 0)
        if scope > 0:
            own.append([])
        elif scope < 0:
            stops += _unpaired(own.pop())
        elif block.type == "inline" and block.info == "own":
            own[-1] += _tags(block, lines, steps)
        elif block.type == "inline":
            stops += _unpaired(_tags(block, lines, steps))
    return sorted(stops + _unpaired(own.pop()))

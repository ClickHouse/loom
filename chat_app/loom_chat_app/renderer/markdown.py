"""An answer's Markdown as blocks, with every link it writes vetted.

The answer is parsed as CommonMark with tables and strikethrough, and raw HTML stays
literal text. A link stays a link only when it is http(s), names no user, and its host is
one a citation names (`cited`): its query and fragment stay only when a cited URL of the
same page carries the same ones. Any other link, a bare URL in the text included, shows as
its label followed by its URL as code, which the platform never makes a link; an image
shows as such a link too, never as an image. A table cell is plain text, so a link in it,
kept or not, reads `label (url)`. Markdown the operator wrote, the welcome text, parses
the same way with every web link it writes kept (`parse_operator`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import SplitResult, urlsplit, urlunsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

from loom_chat_app.renderer import ir

_MD: Final = (
    MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
    .enable("table")
    .enable("strikethrough")
)
_BARE_URL: Final = re.compile(r"(?<![\w/])https?://[^\s<>()\[\]]+[^\s<>()\[\].,;:!?'\"]")
_WEB: Final = frozenset({"http", "https"})
_PUNCTUATION: Final = re.compile(r"[!-/:-@\[-`{-~]")
# The style flag each inline open token sets on the text inside it.
_FLAGS: Final = {"strong_open": "bold", "em_open": "italic", "s_open": "strike"}
_CLOSES: Final = {"strong_close": "bold", "em_close": "italic", "s_close": "strike"}
_Host = tuple[str, int | None]
# What a link the text writes shows as, from its label and URL.
_Vet = Callable[[str, str], tuple[ir.Inline, ...]]


def split_web_url(url: str) -> tuple[SplitResult, _Host] | None:
    """The parts of a web URL with a host and no user, and its host and port; None for
    any other."""
    try:
        u = urlsplit(url)
        host = (u.hostname or "").rstrip(".").lower(), u.port  # a port not a number raises
    except ValueError:
        return None
    if u.scheme not in _WEB or u.username or u.password or not host[0]:
        return None
    return u, host


@dataclass(frozen=True)
class Vetter:
    """The cited URLs by host, which decide the links an answer may keep."""

    by_host: dict[_Host, list[SplitResult]] = field(default_factory=dict)

    @classmethod
    def of(cls, cited: Iterable[str]) -> Vetter:
        by_host: dict[_Host, list[SplitResult]] = {}
        for url in cited:
            if (split := split_web_url(url)) is not None:
                by_host.setdefault(split[1], []).append(split[0])
        return cls(by_host)

    def vet(self, label: str, url: str) -> tuple[ir.Inline, ...]:
        """The link, kept when its host is cited, else as text with its URL as code."""
        split = split_web_url(url)
        if split is None or not (same_host := self.by_host.get(split[1])):
            return as_text(label, url)
        u = split[0]
        same_page = [c for c in same_host if c.path == u.path]
        query = u.query if any(c.query == u.query for c in same_page) else ""
        fragment = u.fragment if any(c.fragment == u.fragment for c in same_page) else ""
        return (ir.Link(label or url, urlunsplit((u.scheme, u.netloc, u.path, query, fragment))),)


def _kept(label: str, url: str) -> tuple[ir.Inline, ...]:
    """The link kept when it is a web link, which every link the operator wrote may be,
    else as text with its URL as code."""
    if split_web_url(url) is None:
        return as_text(label, url)
    return (ir.Link(label or url, url),)


def escape(text: str) -> str:
    """`text` as Markdown that reads as the text itself: every ASCII punctuation mark
    escaped, which CommonMark allows for each."""
    return _PUNCTUATION.sub(r"\\\g<0>", text)


def as_text(label: str, url: str) -> tuple[ir.Inline, ...]:
    """A link the post does not keep: its label, then its URL as code in parentheses."""
    if label in ("", url):
        return (ir.Text(url, code=True),)
    return ir.Text(f"{label} ("), ir.Text(url, code=True), ir.Text(")")


@dataclass
class _Style:
    bold: int = 0
    italic: int = 0
    strike: int = 0

    def text(self, text: str) -> ir.Text:
        return ir.Text(text, bold=self.bold > 0, italic=self.italic > 0, strike=self.strike > 0)


def _flat(tokens: Sequence[Token]) -> str:
    """Inline tokens as plain text: a link's label, an image's alt text."""
    out = []
    for t in tokens:
        if t.type in ("text", "code_inline"):
            out.append(t.content)
        elif t.type == "softbreak":
            out.append(" ")
        elif t.type == "hardbreak":
            out.append("\n")
        elif t.type == "image":
            out.append(t.content)
    return "".join(out)


def _cell(tokens: Sequence[Token]) -> str:
    """A table cell's inline tokens as plain text, a link as `label (url)`."""
    out, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        if t.type == "link_open":
            close = _close(tokens, i, "link_close")
            out.append(ir.link_text(_flat(tokens[i + 1 : close]), str(t.attrGet("href") or "")))
            i = close
        elif t.type == "image":
            out.append(ir.link_text(t.content, str(t.attrGet("src") or "")))
        else:
            out.append(_flat((t,)))
        i += 1
    return "".join(out).strip()


def _close(tokens: Sequence[Token], start: int, kind: str) -> int:
    """The index of the token closing the one at `start`, or the last when none does."""
    return next((j for j in range(start + 1, len(tokens)) if tokens[j].type == kind), len(tokens))


class _Parser:
    def __init__(self, vet: _Vet) -> None:
        self.vet = vet

    def bare(self, text: str, style: _Style) -> Iterator[ir.Inline]:
        """Text with each bare URL in it vetted as a link."""
        last = 0
        for m in _BARE_URL.finditer(text):
            yield style.text(text[last : m.start()])
            yield from self.vet(m.group(), m.group())
            last = m.end()
        yield style.text(text[last:])

    def inlines(self, tokens: Sequence[Token]) -> tuple[ir.Inline, ...]:
        out: list[ir.Inline] = []
        style = _Style()
        i = 0
        while i < len(tokens):
            t = tokens[i]
            if t.type == "text":
                out += self.bare(t.content, style)
            elif t.type == "code_inline":
                out.append(ir.Text(t.content, code=True))
            elif t.type == "softbreak":
                out.append(style.text(" "))
            elif t.type == "hardbreak":
                out.append(style.text("\n"))
            elif t.type in _FLAGS:
                setattr(style, _FLAGS[t.type], getattr(style, _FLAGS[t.type]) + 1)
            elif t.type in _CLOSES:
                setattr(style, _CLOSES[t.type], max(getattr(style, _CLOSES[t.type]) - 1, 0))
            elif t.type == "link_open":
                close = _close(tokens, i, "link_close")
                href = str(t.attrGet("href") or "")
                out += self.vet(_flat(tokens[i + 1 : close]), href)
                i = close
            elif t.type == "image":
                out += self.vet(t.content or "image", str(t.attrGet("src") or ""))
            i += 1
        return ir.merged(out)

    def blocks(self, tokens: Sequence[Token], start: int, end: int) -> list[ir.Block]:
        """The blocks of `tokens[start:end]`, a run of whole block tokens."""
        out: list[ir.Block] = []
        i = start
        while i < end:
            close = self._match(tokens, i)
            block = self._block(tokens, i, close)
            if block is not None:
                out.append(block)
            i = close + 1
        return out

    @staticmethod
    def _match(tokens: Sequence[Token], start: int) -> int:
        """The index of the token that closes the block opened at `start`; `start` for a
        token that opens nothing."""
        if tokens[start].nesting != 1:
            return start
        depth = 0
        for j in range(start, len(tokens)):
            depth += tokens[j].nesting
            if depth == 0:
                return j
        return len(tokens) - 1

    def _inline_at(self, tokens: Sequence[Token], start: int, close: int) -> tuple[ir.Inline, ...]:
        inline = next((t for t in tokens[start:close] if t.type == "inline"), None)
        return self.inlines(inline.children or []) if inline is not None else ()

    def _block(self, tokens: Sequence[Token], start: int, close: int) -> ir.Block | None:
        t = tokens[start]
        if t.type == "paragraph_open":
            inlines = self._inline_at(tokens, start, close)
            return ir.Paragraph(inlines) if inlines else None
        if t.type == "heading_open":
            return ir.Heading(int(t.tag[1:]), self._inline_at(tokens, start, close))
        if t.type in ("bullet_list_open", "ordered_list_open"):
            items = []
            j = start + 1
            while j < close:
                item_close = self._match(tokens, j)
                items.append(tuple(self.blocks(tokens, j + 1, item_close)))
                j = item_close + 1
            first = int(t.attrGet("start") or 1)
            return ir.ListBlock(t.type == "ordered_list_open", first, tuple(items))
        if t.type == "blockquote_open":
            return ir.Quote(tuple(self.blocks(tokens, start + 1, close)))
        if t.type in ("fence", "code_block"):
            lang = t.info.split()[0] if t.info.strip() else ""
            return ir.CodeBlock(t.content.removesuffix("\n"), lang)
        if t.type == "table_open":
            return self._table(tokens, start, close)
        if t.type == "hr":
            return ir.Rule()
        return None

    @staticmethod
    def _table(tokens: Sequence[Token], start: int, close: int) -> ir.Table:
        rows: list[tuple[str, ...]] = []
        row: list[str] = []
        header: tuple[str, ...] = ()
        for t in tokens[start:close]:
            if t.type == "tr_open":
                row = []
            elif t.type == "inline":
                row.append(_cell(t.children or []))
            elif t.type == "tr_close":
                if header:
                    rows.append(tuple(row))
                else:
                    header = tuple(row)
        return ir.Table(header, tuple(rows))


def parse(text: str, cited: Sequence[str]) -> list[ir.Block]:
    """`text`, the answer's Markdown, as blocks; a link it writes stays a link only to a
    host one of `cited` names."""
    tokens = _MD.parse(text)
    return _Parser(Vetter.of(cited).vet).blocks(tokens, 0, len(tokens))


def parse_operator(text: str) -> list[ir.Block]:
    """`text`, Markdown the operator wrote such as the welcome text, as blocks: parsed as
    an answer is, with every web link it writes kept."""
    tokens = _MD.parse(text)
    return _Parser(_kept).blocks(tokens, 0, len(tokens))

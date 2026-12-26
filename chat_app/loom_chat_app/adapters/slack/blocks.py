"""A neutral document as the platform's message payload: blocks, a complete plain-text
fallback, and no link or media previews.

Every text node is escaped (`&`, `<`, `>`), the platform's documented escaping, so no
answer, title, label or name can write a broadcast, group or user mention or a link; a
link is only an `ir.Link`, its URL with `|`, `<` and `>` percent-encoded. Every post sets
`parse: none` and `link_names: false`, so the platform adds no link or mention of its
own either. Buttons go in an actions block, each with an action id under the `loom_`
prefix the event reader maps back to the neutral action. A block of a section takes the
section's id and its number in the document.

The splitter keeps each block and message within `LIMITS`; a block still over the
platform's limit is cut and counted as omitted, a guard that never fires for a split
document.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any, Final

from loom_chat_app.renderer import ir
from loom_chat_app.renderer.split import Limits

LIMITS: Final = Limits(
    blocks_per_message=50,
    chars_per_block=3000,
    chars_per_message=12000,
    table_rows=20,
    table_cols=20,
    table_chars_per_message=10000,
    tables_per_message=1,
)
# A button's action id is the neutral action under this prefix.
ACTION_PREFIX: Final = "loom_"
TEXT_MAX: Final = 3000  # a section's text, a context element's, a table cell's
FALLBACK_MAX: Final = 39_000
# Every post and update: no previews, and no link or mention the platform would add.
POST_OPTIONS: Final = {
    "unfurl_links": False,
    "unfurl_media": False,
    "parse": "none",
    "link_names": False,
}
_MARKS: Final = (("code", "`"), ("strike", "~"), ("italic", "_"), ("bold", "*"))
_URL_CHARS: Final = {"|": "%7C", "<": "%3C", ">": "%3E"}


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _url(url: str) -> str:
    return "".join(_URL_CHARS.get(c, c) for c in url)


def _styled(t: ir.Text) -> str:
    """A text run with its style marks, which go outside its leading and trailing spaces:
    the platform reads no mark next to a space."""
    body = t.text.strip()
    if not body:
        return escape(t.text)
    lead, trail = t.text[: len(t.text) - len(t.text.lstrip())], t.text[len(t.text.rstrip()) :]
    out = escape(body)
    for flag, mark in _MARKS:
        if getattr(t, flag):
            out = f"{mark}{out}{mark}"
    return f"{escape(lead)}{out}{escape(trail)}"


def mrkdwn(inlines: Sequence[ir.Inline], *, plain_style: bool = False) -> str:
    """Inline nodes as the platform's markup: escaped text in its style marks, a link as
    `<url|label>`. `plain_style` leaves the marks out, as in a heading's bold."""
    out = []
    for i in ir.merged(inlines):
        if isinstance(i, ir.Link):
            out.append(f"<{_url(i.url)}|{escape(i.label or i.url)}>")
        elif plain_style:
            out.append(escape(i.text))
        else:
            out.append(_styled(i))
    return "".join(out)


def _text(block: ir.Block) -> str:
    """A block as the platform's markup, for a section's text or a list item's line."""
    match block:
        case ir.Paragraph(inlines):
            return mrkdwn(inlines)
        case ir.Heading(_, inlines):
            text = mrkdwn(inlines, plain_style=True).strip()
            return f"*{text}*" if text else ""
        case ir.Context(inlines):
            return mrkdwn(inlines)
        case ir.ListBlock(ordered, start, items):
            lines = []
            for n, item in enumerate(items, start):
                marker = f"{n}. " if ordered else "• "
                body = "\n\n".join(t for b in item if (t := _text(b)))
                lines.append(ir.indented(body, marker, "    "))
            return "\n".join(lines)
        case ir.Quote(blocks):
            body = "\n\n".join(t for b in blocks if (t := _text(b)))
            return ir.indented(body, "> ", "> ")
        case ir.CodeBlock(text, _):
            return f"```\n{escape(text)}\n```"
        case ir.Table(header, rows):
            return f"```\n{escape(ir.table_text(header, rows))}\n```"
        case ir.Rule():
            return "---"
        case ir.Section(_, blocks):
            return "\n\n".join(t for b in blocks if (t := _text(b)))
        case _:
            return ""


def _cut(text: str, limit: int) -> tuple[str, int]:
    """`text` within `limit`, never cut inside an escaped character, and how many
    characters were left out."""
    if len(text) <= limit:
        return text, 0
    cut = text[:limit]
    amp = cut.rfind("&", limit - 5)
    if amp >= 0 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut, len(text) - len(cut)


def _mrkdwn(text: str) -> dict[str, Any]:
    return {"type": "mrkdwn", "text": text, "verbatim": True}


def _plain(text: str) -> dict[str, Any]:
    return {"type": "plain_text", "text": text, "emoji": False}


def _button(b: ir.Button) -> dict[str, Any]:
    button = {
        "type": "button",
        "action_id": ACTION_PREFIX + b.action,
        "value": b.value,
        "text": _plain(b.text),
    }
    return button | ({"style": b.style} if b.style else {})


class _Blocks:
    def __init__(self) -> None:
        self.out: list[dict[str, Any]] = []
        self.omitted = 0
        self.ids: dict[str, int] = {}

    def add(self, block: ir.Block, block_id: str = "") -> None:
        if isinstance(block, ir.Section):
            for child in block.blocks:
                n = self.ids.get(block.block_id, 0)
                self.ids[block.block_id] = n + 1
                self.add(child, f"{block.block_id}_{n}")
            return
        for item in self._native(block):
            self.out.append(item | ({"block_id": block_id} if block_id else {}))

    def _native(self, block: ir.Block) -> Iterator[dict[str, Any]]:
        match block:
            case ir.Rule():
                yield {"type": "divider"}
            case ir.Actions(buttons):
                if buttons:
                    yield {"type": "actions", "elements": [_button(b) for b in buttons]}
            case ir.Table(header, rows):
                width = max(len(r) for r in (header, *rows))
                table = [[*r, *[""] * (width - len(r))] for r in (header, *rows)]
                yield {"type": "table", "rows": [[self._cell(c) for c in r] for r in table]}
            case ir.Context(inlines):
                if text := self._kept(mrkdwn(inlines)):
                    yield {"type": "context", "elements": [_mrkdwn(text)]}
            case _:
                if text := self._kept(_text(block)):
                    yield {"type": "section", "text": _mrkdwn(text)}

    def _cell(self, text: str) -> dict[str, Any]:
        # The platform refuses an empty cell.
        return {"type": "raw_text", "text": self._kept(text) or " "}

    def _kept(self, text: str) -> str:
        kept, omitted = _cut(text, TEXT_MAX)
        self.omitted += omitted
        return kept


def render(doc: ir.Document) -> ir.Payload:
    """The payload of `doc`, minus where it goes: its blocks, and the escaped plain text
    of the whole document as the fallback. A block with no text adds none. A Home
    document is a view of type `home`, which takes neither the fallback nor the post
    options."""
    built = _Blocks()
    for block in doc.nodes:
        built.add(block)
    fallback, cut = _cut(escape(ir.plain(doc)), FALLBACK_MAX)
    if doc.place == "home":
        return ir.Payload({"type": "home", "blocks": built.out}, fallback, built.omitted)
    body = {"blocks": built.out, "text": fallback, **POST_OPTIONS}
    return ir.Payload(body, fallback, built.omitted + cut)

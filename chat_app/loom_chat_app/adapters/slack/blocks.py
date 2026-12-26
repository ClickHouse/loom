"""A neutral document as the platform's message payload: blocks, a plain-text fallback
and no link or media previews. Buttons go in an actions block, each with an action id
under the `loom_` prefix the event reader maps back to the neutral action.

The markdown and the plain-text fallback are escaped (`&`, `<`, `>`), the platform's
documented escaping, and text and small print go out as `plain_text`, which the platform
never parses, so no answer or name can write a broadcast, group or user mention.
"""

from __future__ import annotations

from typing import Any, Final

from loom_chat_app.renderer import ir

# A button's action id is the neutral action under this prefix.
ACTION_PREFIX: Final = "loom_"
# The platform takes at most 12,000 characters of markdown blocks in one payload.
MARKDOWN_MAX: Final = 11_000
TEXT_MAX: Final = 3_000
CONTEXT_MAX: Final = 2_000
FALLBACK_MAX: Final = 39_000


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _capped(text: str, limit: int) -> str:
    """`text` cut to `limit` at its last line break before it, else at the limit, never
    inside an escaped character."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if (newline := cut.rfind("\n")) > 0:
        return cut[:newline]
    amp = cut.rfind("&", limit - 4)
    return cut[:amp] if amp >= 0 and ";" not in cut[amp:] else cut


def _plain(text: str) -> dict[str, Any]:
    return {"type": "plain_text", "text": text, "emoji": False}


def _button(node: ir.Button) -> dict[str, Any]:
    button = {
        "type": "button",
        "action_id": ACTION_PREFIX + node.action,
        "value": node.value,
        "text": _plain(node.text),
    }
    return button | ({"style": node.style} if node.style else {})


def render(doc: ir.Document) -> ir.Payload:
    """The payload of `doc`, minus where it goes; a node with no text adds no block.
    Markdown past the platform's limit is cut at a line break and counted as omitted."""
    blocks: list[dict[str, Any]] = []
    texts: list[str] = []
    room, omitted = MARKDOWN_MAX, 0
    for node in doc.nodes:
        if not node.text:
            continue
        if isinstance(node, ir.Button):
            if not blocks or blocks[-1]["type"] != "actions":
                blocks.append({"type": "actions", "elements": []})
            blocks[-1]["elements"].append(_button(node))
            continue
        texts.append(node.text)
        if isinstance(node, ir.Markdown):
            escaped = escape(node.text)
            kept = _capped(escaped, room)
            room -= len(kept)
            omitted += len(escaped) - len(kept)
            blocks.append({"type": "markdown", "text": kept})
        elif isinstance(node, ir.Text):
            blocks.append({"type": "section", "text": _plain(node.text[:TEXT_MAX])})
        else:
            blocks.append({"type": "context", "elements": [_plain(node.text[:CONTEXT_MAX])]})
    fallback = _capped(escape("\n\n".join(texts)), FALLBACK_MAX)
    body = {"blocks": blocks, "text": fallback, "unfurl_links": False, "unfurl_media": False}
    return ir.Payload(body, fallback, omitted)

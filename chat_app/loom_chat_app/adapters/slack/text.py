"""The platform's message syntax as the one plain text the core reads.

Mentions, conversation references, links and the platform's group and broadcast
mentions become text through `threads`' helpers, so another adapter writes the same
form. The app's own mention is removed, and attachments follow the text as lines. A name
is display text, never identity: a lookup that fails keeps the label the message carries,
or a neutral word. The app's own answer reads as its text and then its sources as their
titles on one line. `mentions` turns the mentions in an answer's text into the same plain
text before the answer is rendered.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from loom_chat_app import inventory
from loom_chat_app.adapters.base import POST_TYPE, MessageRef, ThreadMessage
from loom_chat_app.renderer.ir import HEADER_BLOCK, OMITTED_BLOCK, SOURCES_BLOCK, link_text
from loom_chat_app.threads import attachment_text, ref_text

_TOKEN: Final = re.compile(r"<([^<>]*)>")
_BROADCASTS: Final = frozenset({"here", "channel", "everyone"})
# The tokens answer text may hold that can be the platform's mentions.
_MENTION: Final = re.compile(r"<([@#!][^<>]*)>")
# A line of the answer's sources: its number, then the source.
_NUMBERED: Final = re.compile(r"^\[\d+\]\s*")
# The blocks of an answer that are not its text, by their ids' prefixes: its header and
# the line in place of the end of its body.
_NOT_TEXT: Final = (HEADER_BLOCK + "_", OMITTED_BLOCK + "_")


@dataclass(frozen=True)
class Names:
    """What a rendering looks up: the app's own user and bot ids, and a person's display
    name or a conversation's name, each "" when it cannot be read."""

    own_user: str
    own_bot: str
    person: Callable[[str], Awaitable[str]]
    conversation: Callable[[str], Awaitable[str]]


def unescape(text: str) -> str:
    """The platform's escaping undone: `&lt;`, `&gt;` and `&amp;`."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


async def _token(body: str, names: Names) -> str:
    target, _, label = body.partition("|")
    label = unescape(label)
    if target.startswith("#"):
        ref_id = target[1:]
        return ref_text(label or await names.conversation(ref_id), ref_id)
    if target.startswith("@"):
        user = target[1:]
        if user == names.own_user:
            return ""
        return await names.person(user) or label or "someone"
    if target.startswith("!subteam^"):
        return label or "@group"
    if target.startswith("!date^"):
        return label
    if target.startswith("!"):
        return f"@{target[1:]}" if target[1:] in _BROADCASTS else label
    url = unescape(target)
    if url.startswith("mailto:"):
        return label or url.removeprefix("mailto:")
    return link_text(label, url)


async def plain(text: str, names: Names) -> str:
    """`text`, in the platform's syntax, as plain text."""
    out: list[str] = []
    last = 0
    for token in _TOKEN.finditer(text):
        out += [unescape(text[last : token.start()]), await _token(token.group(1), names)]
        last = token.end()
    out.append(unescape(text[last:]))
    return "".join(out).strip()


def _is_mention(body: str) -> bool:
    """Whether a token's body is one of the platform's mentions: a person, a conversation,
    a group, a date or a broadcast."""
    target = body.partition("|")[0]
    return (
        target.startswith(("@", "#", "!subteam^", "!date^"))
        or target.removeprefix("!") in _BROADCASTS
    )


async def mentions(text: str, names: Names) -> str:
    """Answer text with each of the platform's mentions in the plain text a message reads
    as (`plain`): a person as their display name, a broadcast as `@here`, `@channel` or
    `@everyone`, a group as its handle, a conversation as `#name (id C1)`, a date as its
    label, and the app's own mention removed. Other markup, such as HTML's
    `<!DOCTYPE html>`, keeps its text, which the renderer's escaping keeps inert."""
    out: list[str] = []
    last = 0
    for token in _MENTION.finditer(text):
        body = token.group(1)
        said = await _token(body, names) if _is_mention(body) else token.group()
        out += [text[last : token.start()], said]
        last = token.end()
    out.append(text[last:])
    return "".join(out)


def _part(item: Mapping[str, Any]) -> str:
    """The `part` of the app's post metadata, "" when the post carries none."""
    meta = item.get("metadata")
    if not isinstance(meta, Mapping) or meta.get("event_type") != POST_TYPE:
        return ""
    payload = meta.get("event_payload")
    return str(payload.get("part") or "") if isinstance(payload, Mapping) else ""


def _mrkdwn_text(text: str, *, urls: bool) -> str:
    """A block's markup as plain text: each link as `label (url)`, or its label alone
    without `urls`, and the escaping undone."""

    def link(m: re.Match[str]) -> str:
        url, _, label = m.group(1).partition("|")
        return link_text(unescape(label), unescape(url)) if urls else unescape(label or url)

    return unescape(_TOKEN.sub(link, text))


def _block_text(block: Mapping[str, Any], *, urls: bool = True) -> str:
    kind = block.get("type")
    if kind in ("section", "markdown"):
        text = block.get("text")
        raw = text.get("text") if isinstance(text, Mapping) else text
        return _mrkdwn_text(str(raw or ""), urls=urls)
    if kind == "context":
        return " ".join(
            _mrkdwn_text(str(e.get("text") or ""), urls=urls)
            for e in block.get("elements") or ()
            if isinstance(e, Mapping)
        )
    if kind == "table":
        return "\n".join(
            " | ".join(str(c.get("text") or "") for c in row if isinstance(c, Mapping))
            for row in block.get("rows") or ()
            if isinstance(row, list)
        )
    return ""


def _answer_text(item: Mapping[str, Any]) -> str:
    """The app's answer: the text of its blocks, then its sources, the blocks under
    `SOURCES_BLOCK` but their heading, as `Sources: <title>; <title>`. Its header, the
    omitted line and the small print under it (`context` blocks, such as its support
    lines and cost footer) are left out: none is the answer's text."""
    blocks = [b for b in item.get("blocks") or () if isinstance(b, Mapping)]
    if not blocks:
        return unescape(str(item.get("text") or ""))
    heading = inventory.text("sources_heading", {})
    texts: list[str] = []
    titles: list[str] = []
    for b in blocks:
        block_id = str(b.get("block_id") or "")
        if block_id.startswith(SOURCES_BLOCK + "_"):
            if (title := _block_text(b, urls=False).strip()) and title != heading:
                titles.append(_NUMBERED.sub("", title))
        elif b.get("type") == "context" or block_id.startswith(_NOT_TEXT):
            continue
        elif text := _block_text(b).strip():
            texts.append(text)
    answer = "\n\n".join(texts)
    return f"{answer}\nSources: {'; '.join(titles)}" if titles else answer


def _bot_name(item: Mapping[str, Any]) -> str:
    profile = item.get("bot_profile")
    named = profile.get("name") if isinstance(profile, Mapping) else None
    return str(named or item.get("username") or "")


def bare(conversation: str, item: Mapping[str, Any], own_bot: str) -> ThreadMessage | None:
    """A message as `conversations.replies` returns it, with its text and author's name
    left "", which is all of it that reads with no lookup; None for a deleted one or one
    with no time."""
    key = str(item.get("ts") or "")
    try:
        sent_at = datetime.fromtimestamp(float(key), UTC)
    except ValueError:
        return None
    if item.get("subtype") == "tombstone":
        return None
    user, bot_id = str(item.get("user") or ""), str(item.get("bot_id") or "")
    is_self = bool(bot_id) and bot_id == own_bot
    files = tuple(
        str(f["name"]) for f in item.get("files") or () if isinstance(f, Mapping) and f.get("name")
    )
    from_bot = bool(bot_id) or item.get("subtype") == "bot_message"
    part = _part(item) if is_self else ""
    ref = MessageRef(conversation, key)
    return ThreadMessage(ref, user or bot_id, "", from_bot, "", is_self, files, part, sent_at)


async def whole(message: ThreadMessage, item: Mapping[str, Any], names: Names) -> ThreadMessage:
    """`message`, `item`'s bare reading, with its text and its author's name."""
    if message.is_self and message.meta_part == "answer":
        text = _answer_text(item)
    else:
        text = await plain(str(item.get("text") or ""), names)
    text = "\n".join([*([text] if text else []), *map(attachment_text, message.files)])
    if message.is_self:
        name = ""
    elif item.get("bot_id"):
        name = _bot_name(item)
    else:
        name = await names.person(message.author) if message.author else ""
    return replace(message, text=text, author_name=name)


async def render(conversation: str, item: Mapping[str, Any], names: Names) -> ThreadMessage | None:
    """A message as `conversations.replies` returns it, as the core reads it; None for a
    deleted one or one with no time."""
    message = bare(conversation, item, names.own_bot)
    return None if message is None else await whole(message, item, names)

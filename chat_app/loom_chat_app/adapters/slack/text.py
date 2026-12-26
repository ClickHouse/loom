"""The platform's message syntax as the one plain text the core reads.

Mentions, conversation references, links and the platform's group and broadcast
mentions become text through `threads`' helpers, so another adapter writes the same
form. The app's own mention is removed, and attachments follow the text as lines. A name
is display text, never identity: a lookup that fails keeps the label the message carries,
or a neutral word. The app's own answer reads as its text and then its sources as their
titles on one line.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Final

from loom_chat_app.adapters.base import POST_TYPE, MessageRef, ThreadMessage
from loom_chat_app.threads import attachment_text, link_text, ref_text

_TOKEN: Final = re.compile(r"<([^<>]*)>")
_BROADCASTS: Final = frozenset({"here", "channel", "everyone"})
# A line of the answer's sources: its number, then the source.
_NUMBERED: Final = re.compile(r"^\[\d+\]\s*")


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


def _part(item: Mapping[str, Any]) -> str:
    """The `part` of the app's post metadata, "" when the post carries none."""
    meta = item.get("metadata")
    if not isinstance(meta, Mapping) or meta.get("event_type") != POST_TYPE:
        return ""
    payload = meta.get("event_payload")
    return str(payload.get("part") or "") if isinstance(payload, Mapping) else ""


def _answer_text(item: Mapping[str, Any]) -> str:
    """The app's answer: its text, the last markdown block, then the small print after
    it, its sources, as `Sources: <title>; <title>`."""
    blocks = [b for b in item.get("blocks") or () if isinstance(b, Mapping)]
    texts = [i for i, b in enumerate(blocks) if b.get("type") == "markdown"]
    if not texts:
        return unescape(str(item.get("text") or ""))
    titles = [
        _NUMBERED.sub("", line)
        for block in blocks[texts[-1] + 1 :]
        if block.get("type") == "context"
        for element in block.get("elements") or ()
        if isinstance(element, Mapping)
        for line in str(element.get("text") or "").splitlines()
        if line.strip()
    ]
    answer = unescape(str(blocks[texts[-1]].get("text") or ""))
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

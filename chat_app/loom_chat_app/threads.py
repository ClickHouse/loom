"""Questions and thread history in one plain rendering, and the lines a follow-up adds.

Every adapter writes a message's text with the helpers here and `ir.link_text`, so the
core reads one form whatever the platform: a conversation reference as `#name (id C1)`,
a link as `label (url)`, an attachment as `[attachment: name]`. A follow-up sends the newest
`threads.history_messages` messages of its thread before its question, each cut to
Loom's bound on one message and labelled with who said it. The labels are untrusted
text the model reads, never identity. The store holds no text, so the thread is read
from the platform for each request and kept only in memory.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Final, Literal

from loom_chat_app import inventory, limits, logs, metrics
from loom_chat_app.adapters.base import (
    THREAD_MAX,
    Adapter,
    ConversationKind,
    MessageRef,
    PlatformError,
    ThreadMessage,
    ThreadRef,
)
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Turn

CUT_MARK: Final = " [cut]"
# Who said a history message: the asker, another person, a bot, or the app in an answer.
Speaker = Literal["asker", "person", "bot", "assistant"]
# Loom's bound on a history message's display name.
NAME_CHARS: Final = 64
ATTACHMENT_NAME_CHARS: Final = 120
_SPACE: Final = re.compile(r"\s+")


def cut(text: str, limit: int = limits.MAX_MESSAGE_CHARS) -> str:
    """`text` when it fits in `limit` characters, else its start ending in `CUT_MARK`."""
    if len(text) <= limit:
        return text
    return text[: limit - len(CUT_MARK)] + CUT_MARK


def ref_text(name: str, ref_id: str) -> str:
    """A conversation reference: `#general (id C1)`, or `#(id C1)` with no name."""
    return f"#{name} (id {ref_id})" if name else f"#(id {ref_id})"


def attachment_text(name: str) -> str:
    return f"[attachment: {name[:ATTACHMENT_NAME_CHARS]}]"


def _one_line(text: str) -> str:
    return _SPACE.sub(" ", text).strip()


def session_title(question: str) -> str:
    """A session's title: the question's first characters on one line. Set with no
    model call; the platform keeps the first question's."""
    return _one_line(question)[: limits.SESSION_TITLE_CHARS]


def reply_thread(turn: Turn) -> str:
    """The thread the turn's question replies in; "" for a question at the top of its
    conversation, which starts its own thread."""
    return "" if turn.thread_key == turn.message_key else turn.thread_key


async def replies(
    adapter: Adapter, turn: Turn, question: ThreadMessage, *, keep: int
) -> list[ThreadMessage]:
    """The thread the turn's question replies in, oldest first, read for a history of at
    most `keep` messages before the question; [] for a question at the top of its
    conversation."""
    if not (thread_key := reply_thread(turn)):
        return []
    ref = ThreadRef(turn.conversation, thread_key)
    return await adapter.thread(ref, before=question.sent_at, keep=keep)


def dm_capped(
    kind: ConversationKind, question: ThreadMessage, thread: Sequence[ThreadMessage], cap: int
) -> bool:
    """Whether the question is past `cap` human messages in a thread of a direct
    conversation, counted over the whole thread up to it."""
    if kind != "direct":
        return False
    return sum(1 for m in thread if not m.from_bot and m.sent_at <= question.sent_at) > cap


def _speaker(m: ThreadMessage, requester: str) -> Speaker | None:
    """Who said `m`; None for the app's own posts but its answers: its progress
    messages, notes and pointers say nothing the model needs."""
    if m.is_self:
        return "assistant" if m.meta_part == "answer" else None
    if m.from_bot:
        return "bot"
    return "asker" if m.author == requester else "person"


def _item(m: ThreadMessage, speaker: Speaker) -> dict[str, str]:
    item = {
        "role": "assistant" if speaker == "assistant" else "user",
        "content": cut(m.text),
        "speaker": speaker,
    }
    if m.author_name and speaker != "assistant":
        item["name"] = m.author_name[:NAME_CHARS]
    return item


def _said_before(
    thread: Sequence[ThreadMessage], question: ThreadMessage, requester: str, lead: str | None
) -> list[tuple[ThreadMessage, Speaker]]:
    """The thread's messages with text sent before `question`, each with who said it, but
    the app's posts other than its answers and the message `lead` names, which the
    history already starts with (None for none)."""
    said: list[tuple[ThreadMessage, Speaker]] = []
    for m in thread:
        if m.sent_at >= question.sent_at or m.ref.key in (question.ref.key, lead):
            continue
        if m.text.strip() and (speaker := _speaker(m, requester)) is not None:
            said.append((m, speaker))
    return said


async def _read_again(adapter: Adapter, ref: MessageRef) -> ThreadMessage | None:
    """The message as it reads now; None when it is gone or the app can no longer read
    it, such as after it was removed from the conversation."""
    try:
        return await adapter.message(ref)
    except PlatformError as e:
        if e.retryable:
            raise
        return None


async def history(
    adapter: Adapter,
    turn: Turn,
    question: ThreadMessage,
    thread: Sequence[ThreadMessage],
    *,
    origin: Turn | None,
    limit: int,
) -> list[dict[str, str]]:
    """The labelled messages a follow-up sends before its question, oldest first: the
    newest `limit` of its thread before it, with the app's answers and without its other
    posts. A reply under an answer delivered to the asker's direct conversation
    (`origin`, the turn that answer was for) starts with the question that answer was
    for, read again where it was asked, and the answer, the thread's root; both always
    count among the `limit`. A thread read that stopped at `THREAD_MAX` before the
    question holds the thread's start, not what was said just before it: none of it is
    sent, and the log says so."""
    origin_pair: list[tuple[ThreadMessage, Speaker]] = []
    if origin is not None:
        asked = await _read_again(adapter, MessageRef(origin.conversation, origin.message_key))
        if asked is not None:
            origin_pair.append((asked, "asker"))
        if (root := next((m for m in thread if m.ref.key == turn.thread_key), None)) is not None:
            origin_pair.append((root, "assistant"))
    kept_origin = [(m, s) for m, s in origin_pair if m.text.strip()][-limit:]
    truncated = len(thread) >= THREAD_MAX and thread[-1].sent_at < question.sent_at
    lead = turn.thread_key if origin is not None else None
    picked = [] if truncated else _said_before(thread, question, turn.requester, lead)
    # The newest of them that fit beside the origin pair, which never takes more than
    # `limit`.
    room = limit - len(kept_origin)
    chosen = kept_origin + picked[max(len(picked) - room, 0) :]
    items = [_item(m, s) for m, s in chosen]
    over = sum(1 for m, _ in chosen if len(m.text) > limits.MAX_MESSAGE_CHARS)
    metrics.HISTORY_SENT.record(len(items))
    if over:
        metrics.HISTORY_CUT.add(over)
    if thread:
        logs.info(
            "history",
            turn_id=turn.turn_id,
            request_id=turn.request_id,
            items=len(items),
            cut=over,
            truncated=truncated,
        )
    return items


async def late_line(
    adapter: Adapter, turn: Turn, *, now: datetime, after_s: int
) -> tuple[ir.Block, ...]:
    """The line an answer starts with once it comes more than `after_s` after its
    question: how many messages anyone but the app posted since, where the question was
    asked; () when it is on time, none were, or the count failed. An edit asks when
    intake stored it, not when its message was posted. Read once Loom answered, so a
    failure drops the line rather than the answer."""
    asked_at = turn.created_at if turn.event_kind == "edit" else turn.posted_at
    if (now - asked_at).total_seconds() <= after_s:
        return ()
    try:
        n, more = await adapter.count_since(
            turn.conversation, reply_thread(turn), asked_at, limit=limits.LATE_COUNT_LIMIT
        )
    except PlatformError as e:
        logs.warning("late_count_failed", turn_id=turn.turn_id, error=e.code)
        return ()
    if not n:
        return ()
    entry = "late_reply_many" if more else "late_reply_one" if n == 1 else "late_reply"
    return inventory.document(entry, {"n": str(n)}).nodes


def delivery_header(question: str, link: str) -> tuple[ir.Block, ...]:
    """The blocks an answer delivered to the asker's direct conversation starts with: the
    question, cut to `DM_HEADER_CHARS` on one line, as a quote, and a link to it."""
    quoted = _one_line(question)
    if len(quoted) > limits.DM_HEADER_CHARS:
        quoted = quoted[: limits.DM_HEADER_CHARS] + "…"
    asked = inventory.text("dm_header", {"question": quoted})
    label = inventory.text("dm_header_link", {})
    return ir.Quote((ir.Paragraph((ir.Text(asked),)),)), ir.Paragraph((ir.Link(label, link),))

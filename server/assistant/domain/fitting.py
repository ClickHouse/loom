"""The caller's earlier messages fitted into an answer's context, as fenced, labelled data.

`fit` keeps the first user message, then the newest whole messages, within a budget of
bytes counted as the context bound counts them, and cuts the first message that does not
fit when enough of the budget is left. `render` writes what it kept as one text: each
message in a fence that carries its speaker and name lines, labels the caller supplied
that the model is told never to read as identity or authority (`instructions`). Pure: no
I/O.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Final, Literal

from server.assistant.domain.limits import MAX_HISTORY
from server.memory.domain.prompt_fence import NONCE_CHARS, fence_block

# What ends a message cut to fit.
CUT_MARK: Final = "\n[cut]"
# Budget left, in bytes, below which nothing is cut: a shorter start says too little.
CUT_MIN: Final = 1000


# Who said an earlier message, as its caller labels it: the person asking, another
# person, a bot, or the assistant itself.
Speaker = Literal["asker", "person", "bot", "assistant"]


@dataclass(frozen=True)
class HistoryItem:
    """One earlier message: `user` or `assistant`, its text, and who said it as the
    caller labels it, untrusted: a display `name` ('' for none) and a `speaker`."""

    role: Literal["user", "assistant"]
    content: str
    name: str
    speaker: Speaker


@dataclass(frozen=True)
class HistoryUsed:
    """The earlier messages the model read, whole or cut (`read`), those left out to fit
    the budget, and how many of those read were cut."""

    read: int
    left_out: int
    cut: int


@dataclass(frozen=True)
class Omission:
    """`count` earlier messages in a row left out, in their place."""

    count: int


def default_speaker(role: str) -> Speaker:
    """Who said a message the caller did not label: the asker, or the assistant itself."""
    return "assistant" if role == "assistant" else "asker"


def budget(option: int | None, share: float, context_bytes: int) -> int:
    """The history budget in bytes, the unit `fit` measures (`_json_bytes`): `share` of
    the context bound, lowered to `option` when it is smaller. `option` counts bytes too,
    so a multibyte history never gets more room than the option names."""
    whole = int(share * context_bytes)
    return whole if option is None else min(option, whole)


def _json_bytes(text: str) -> int:
    """The bytes `text` takes in a model request as the context bound counts them: UTF-8
    inside the request's JSON, where a newline, carriage return, tab, backspace, form
    feed, quote or backslash takes two bytes and any other C0 control character six. A
    lone surrogate counts as the three bytes it would take, never as a failure."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass")) - 2


def _omission(count: int) -> str:
    noun = "message" if count == 1 else "messages"
    return f"[{count} earlier {noun} left out to fit this answer's history budget]"


# A message's fence markers, its number at its longest, its nonce, and the blank line
# after it, which after the last message is the one before the question's text.
FENCE_BYTES: Final = _json_bytes(
    fence_block("history", str(MAX_HISTORY), "", "0" * NONCE_CHARS) + "\n\n"
)
# The omission line at its longest, and the blank line after it.
OMISSION_BYTES: Final = _json_bytes(_omission(MAX_HISTORY) + "\n\n")


def _header(item: HistoryItem) -> str:
    """The label lines that open a message's fenced body. Whitespace runs in the name
    become one space, so a name cannot write a line of its own."""
    name = " ".join(item.name.split())
    return f"speaker: {item.speaker}\n" + (f"name: {name}\n" if name else "")


def _cost(item: HistoryItem) -> int:
    return _json_bytes(_header(item) + item.content) + FENCE_BYTES


def _cut(item: HistoryItem, room: int) -> HistoryItem:
    """`item` with the longest start of its text that fits `room` bytes with its labels,
    fence and `CUT_MARK`; a character is never split."""
    keep = room - FENCE_BYTES - _json_bytes(_header(item) + CUT_MARK)
    text = item.content
    # A longer start never takes fewer bytes, so the prefix lengths are searched in order.
    end = bisect_right(range(1, len(text) + 1), keep, key=lambda n: _json_bytes(text[:n]))
    return replace(item, content=text[:end] + CUT_MARK)


def fit(
    items: Sequence[HistoryItem], budget_bytes: int
) -> tuple[list[HistoryItem | Omission], HistoryUsed]:
    """Keep the first user message (the first message when none is the user's), then the
    others newest first, within `budget_bytes` (each message costs its text and label
    lines as `_json_bytes` counts them, and `FENCE_BYTES`). The first message that does
    not fit is cut (its start kept, then `CUT_MARK`) when at least `CUT_MIN` bytes are
    left, and fitting stops there. Each run of messages left out is one `Omission` in its
    place: at most one before the first user message and one after it."""
    costs = [_cost(item) for item in items]
    if sum(costs) <= budget_bytes:
        return list(items), HistoryUsed(len(items), 0, 0)
    first = next((i for i, item in enumerate(items) if item.role == "user"), 0)
    # Room left for an omission line after the first user message, and one before it
    # when it is not the first message.
    room = budget_bytes - OMISSION_BYTES * (2 if first else 1)
    taken: dict[int, HistoryItem] = {}
    cut = 0
    # The first user message, then those after it newest first, then those before it.
    for i in (first, *range(len(items) - 1, first, -1), *range(first - 1, -1, -1)):
        if costs[i] <= room:
            taken[i] = items[i]
            room -= costs[i]
            continue
        if room >= CUT_MIN:
            taken[i] = _cut(items[i], room)
            cut = 1
        break
    entries: list[HistoryItem | Omission] = []
    for kept, run in groupby(range(len(items)), key=taken.__contains__):
        if kept:
            entries.extend(taken[i] for i in run)
        else:
            entries.append(Omission(len(list(run))))
    return entries, HistoryUsed(len(taken), len(items) - len(taken), cut)


def render(entries: Sequence[HistoryItem | Omission], nonce: str) -> str:
    """`entries` as one text, blocks apart by a blank line: each message as
    `fence_block("history", <its number>, <label lines and text>, nonce)`, numbered from
    1, and an omission as one line outside any fence."""
    blocks: list[str] = []
    number = 0
    for entry in entries:
        if isinstance(entry, Omission):
            blocks.append(_omission(entry.count))
            continue
        number += 1
        blocks.append(fence_block("history", str(number), _header(entry) + entry.content, nonce))
    return "\n\n".join(blocks)


__all__ = [
    "CUT_MARK",
    "CUT_MIN",
    "FENCE_BYTES",
    "OMISSION_BYTES",
    "HistoryItem",
    "HistoryUsed",
    "Omission",
    "Speaker",
    "budget",
    "default_speaker",
    "fit",
    "render",
]

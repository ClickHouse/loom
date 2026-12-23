"""Exact lookup keys from a source extractor's key outputs
(docs/guides/source-profiles.md#key-outputs): each accepted match of an extractor that
declares `output: [key{kind}]` becomes the key `<kind>:<value>` of the chunks that hold
its span, stored on the chunks and listed by a profile's dry run. A match inside a
passage the text hides gives no key (`extraction.key_matches`), so no key holds hidden
text. Pure.
"""

from __future__ import annotations

import dataclasses
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.extraction import KeyMatch

# The longest key kind. The profile's schema holds a kind to lowercase letters, digits
# and `_`, starting with a letter; a key kind may not take a kind a source row carries
# either.
# not a setting: stored profiles and the keys their writes stored hold kinds up to it
KEY_KIND_CHARS_MAX: Final = 32
# not a setting: a key is an identifier, and the keys bloom index matches whole values
KEY_VALUE_CHARS_MAX: Final = 128
# The count of key matches whose value gives no key.
KEY_TOO_LONG: Final = "key_too_long"


@dataclass(frozen=True, slots=True)
class KeySpan:
    """One key a write stores: its kind, its value and the match's characters in the
    stored text."""

    kind: str
    value: str
    start: int
    end: int

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.value}"


def key_value(value: str) -> str | None:
    """A key's value: `value` stripped; None when that is empty or longer than
    KEY_VALUE_CHARS_MAX."""
    v = value.strip()
    return v if v and len(v) <= KEY_VALUE_CHARS_MAX else None


# The spans a write keys an item's chunks with, and the counts of the key matches that
# give no key, by reason.
type KeyRun = tuple[list[KeySpan], Counter[str]]


def spans_of(matches: Iterable[KeyMatch]) -> KeyRun:
    """The key matches as the spans a write keys its chunks with, in the order given; a
    match whose value is empty or too long (`key_value`) is dropped and counted
    `key_too_long`."""
    spans: list[KeySpan] = []
    dropped: Counter[str] = Counter()
    for m in matches:
        if (value := key_value(m.value)) is None:
            dropped[KEY_TOO_LONG] += 1
        else:
            spans.append(KeySpan(m.kind, value, m.start, m.end))
    return spans, dropped


def assign(chunks: Sequence[Chunk], spans: Sequence[KeySpan]) -> list[Chunk]:
    """`chunks` with the keys of `spans`: each span's key goes to every chunk whose text,
    `[char_start, char_start + len(text))`, holds the whole span, else to the window its
    start falls in (the chunk with the latest start at or before it), or, for a start in
    the padding before a window the span reaches, to that window. A key thus goes only
    to a chunk its span overlaps when one does: a write cuts each hidden passage into
    chunks of its own, so a span outside them (`extraction.key_matches`) never keys one,
    nor a held value's chunk, whose keys the insert clears. A chunk's keys keep the text
    order of their spans, each key once. A chunk no key reaches is the same object."""
    if not spans or not chunks:
        return list(chunks)
    order = sorted(range(len(chunks)), key=lambda i: chunks[i].char_start)
    starts = [chunks[i].char_start for i in order]
    ends = [chunks[i].char_start + len(chunks[i].text) for i in order]
    # A chunk that starts more than the longest chunk before a span holds none of it.
    reach = max(len(c.text) for c in chunks)
    keys: dict[int, dict[str, None]] = {}
    for s in sorted(spans, key=lambda s: (s.start, s.end)):
        last = bisect_right(starts, s.start) - 1
        holders = []
        for at in range(last, -1, -1):
            if s.start - starts[at] > reach:
                break
            if s.end <= ends[at]:
                holders.append(order[at])
        if not holders:
            at = max(last, 0)
            if ends[at] <= s.start and at + 1 < len(order) and starts[at + 1] < s.end:
                at += 1  # a start in the padding after a window: the next one
            holders = [order[at]]
        for i in holders:
            keys.setdefault(i, {})[s.key] = None
    return [
        dataclasses.replace(c, keys=(*c.keys, *(k for k in keys[i] if k not in c.keys)))
        if i in keys
        else c
        for i, c in enumerate(chunks)
    ]

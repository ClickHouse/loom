"""A position named in a question, as the bounds memory.search already takes.

`between A and B` is exclusive of the two bounds. `A to B` and `A through B`
include them. `after` and `before` are the one adjacent position. A number
that does not fit a signed 64-bit integer is no position, and the question
is searched as written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

_WORD = r"(?:steps|step|turns|turn)"
_BETWEEN = re.compile(
    rf"\bbetween\s+{_WORD}\s+(\d+)\s+and\s+(?:{_WORD}\s+)?(\d+)\b",
    re.IGNORECASE,
)
_RANGE = re.compile(
    rf"\b(?:from\s+)?{_WORD}\s+(\d+)\s+(?:to|through)\s+(?:{_WORD}\s+)?(\d+)\b",
    re.IGNORECASE,
)
_AFTER = re.compile(
    rf"\b(?:right\s+)?(?:after|following|followed)\s+{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)
_BEFORE = re.compile(
    rf"\b(?:right\s+)?(?:before|preceding)\s+{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)
_STEP_AFTER = re.compile(
    rf"\b{_WORD}\s+(?:right\s+)?(?:after|following)\s+(\d+)\b",
    re.IGNORECASE,
)
_STEP_BEFORE = re.compile(
    rf"\b{_WORD}\s+(?:right\s+)?(?:before|preceding)\s+(\d+)\b",
    re.IGNORECASE,
)
_EXACT = re.compile(
    rf"\b(?:at|on|during\s+)?{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SeqFilter:
    """The position bounds a question names. An empty range (`seq_from` above
    `seq_to`) matches nothing."""

    seq: int | None = None
    seq_from: int | None = None
    seq_to: int | None = None

    def asked(self) -> bool:
        return self.seq is not None or self.seq_from is not None or self.seq_to is not None


def position_asked(query: Any) -> bool:
    """Whether `query` already names a position bound."""
    return any(
        getattr(query, name, None) is not None for name in ("seq", "seq_from", "seq_to", "near_seq")
    )


def window_bounds(near: int, window: int) -> tuple[int, int]:
    """The inclusive positions around `near`, clamped to a signed 64-bit integer."""
    return (max(_INT64_MIN, near - window), min(_INT64_MAX, near + window))


def _num(text: str) -> int | None:
    try:
        value = int(text)
    except ValueError:
        return None
    if value < _INT64_MIN or value > _INT64_MAX:
        return None
    return value


def _pair(match: re.Match[str]) -> tuple[int, int] | None:
    left, right = _num(match.group(1)), _num(match.group(2))
    if left is None or right is None:
        return None
    return (left, right) if left <= right else (right, left)


def seq_filter_for(question: str) -> SeqFilter | None:
    """The first position the question names, or None when it names none."""
    if not question:
        return None
    between = _BETWEEN.search(question)
    if between:
        bounds = _pair(between)
        if bounds is None:
            return None
        lo, hi = bounds
        return SeqFilter(seq_from=lo + 1, seq_to=hi - 1)
    spanned = _RANGE.search(question)
    if spanned:
        bounds = _pair(spanned)
        if bounds is None:
            return None
        lo, hi = bounds
        return SeqFilter(seq_from=lo, seq_to=hi)
    after = _AFTER.search(question) or _STEP_AFTER.search(question)
    if after:
        value = _num(after.group(1))
        if value is None or value == _INT64_MAX:
            return None
        return SeqFilter(seq=value + 1)
    before = _BEFORE.search(question) or _STEP_BEFORE.search(question)
    if before:
        value = _num(before.group(1))
        if value is None or value == _INT64_MIN:
            return None
        return SeqFilter(seq=value - 1)
    exact = _EXACT.search(question)
    if exact:
        value = _num(exact.group(1))
        if value is None:
            return None
        return SeqFilter(seq=value)
    return None

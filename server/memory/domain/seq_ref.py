"""A position named in a question, as the bounds memory.search already takes.

`between A and B`, `A to B`, `A through B` and `A up to B` include both ends.
`until`, `up to`, `up until`, `prior to` and `by the end of` step N keep every
position through N. `the first N steps` keeps every position through N, or one
below N when stored positions start at 0. `after the first N steps` keeps every
position after that span, and `before` it keeps every position before the span
starts. `the first N steps after` or `before` another step are those N
positions. `before` step N at the start of a sentence, or with a comma after
it, keeps every position below N. `after` and `the step before` are the one
adjacent position. A number that does not fit a signed 64-bit integer is no
position, and the question is searched as written.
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
    rf"\b(?:from\s+)?{_WORD}\s+(\d+)\s+(?:up\s+to|to|through)\s+(?:{_WORD}\s+)?(\d+)\b",
    re.IGNORECASE,
)
_THROUGH = re.compile(
    rf"\b(?:by\s+the\s+end\s+of|up\s+until|up\s+to|until|prior\s+to)\s+{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)
_RELATION = r"after|following|followed|before|preceding"
_FIRST = re.compile(
    rf"\bfirst\s+(\d+)\s+{_WORD}\b",
    re.IGNORECASE,
)
# "the first N steps after step M", not the run so far.
_FIRST_ANCHORED = re.compile(
    rf"\bfirst\s+(\d+)\s+{_WORD}\s+(?:right\s+)?({_RELATION})\s+(?:{_WORD}\s+)?(\d+)\b",
    re.IGNORECASE,
)
# "after the first N steps": the span is the reference, not the bound.
_ANCHORED_FIRST = re.compile(
    rf"\b(right\s+)?({_RELATION})\s+(?:the\s+)?first\s+(\d+)\s+{_WORD}\b",
    re.IGNORECASE,
)
_ATTACHED_BEFORE = re.compile(
    rf"(?:right\s+)?(?:{_RELATION})\s+(?:the\s+)?$",
    re.IGNORECASE,
)
_ATTACHED_AFTER = re.compile(
    rf"^\s*(?:right\s+)?(?:{_RELATION})\b",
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
_BEFORE_STEP = re.compile(
    rf"\bbefore\s+{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)
_EXACT = re.compile(
    rf"\b(?:at|on|during\s+)?{_WORD}\s+(\d+)\b",
    re.IGNORECASE,
)
_RIGHT_BEFORE = re.compile(r"\bright\s+$", re.IGNORECASE)


@dataclass(frozen=True)
class SeqFilter:
    """The position bounds a question names. An empty range (`seq_from` above
    `seq_to`) matches nothing. `leading_count` is set for "the first N steps"."""

    seq: int | None = None
    seq_from: int | None = None
    seq_to: int | None = None
    leading_count: int | None = None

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


def _closed(match: re.Match[str]) -> SeqFilter | None:
    bounds = _pair(match)
    if bounds is None:
        return None
    lo, hi = bounds
    return SeqFilter(seq_from=lo, seq_to=hi)


def _upper(match: re.Match[str]) -> SeqFilter | None:
    value = _num(match.group(1))
    if value is None:
        return None
    return SeqFilter(seq_to=value)


def _after(word: str) -> bool:
    return word.lower() in {"after", "following", "followed"}


def _fits(value: int) -> bool:
    return _INT64_MIN <= value <= _INT64_MAX


def _anchored_window(match: re.Match[str]) -> SeqFilter | None:
    """The N positions after or before a named step, both ends included."""
    count, anchor = _num(match.group(1)), _num(match.group(3))
    if count is None or anchor is None or count < 1:
        return None
    if _after(match.group(2)):
        start, end = anchor + 1, anchor + count
    else:
        start, end = anchor - count, anchor - 1
    if not _fits(start) or not _fits(end):
        return None
    return SeqFilter(seq_from=start, seq_to=end)


def _span_end(count: int, *, starts_at_zero: bool) -> int:
    return count - 1 if starts_at_zero else count


def _referenced_span(match: re.Match[str], *, starts_at_zero: bool) -> SeqFilter | None:
    """Positions on the named side of "the first N steps".

    "right after" and "right before" stay the one adjacent position. A plain
    after or before keeps the whole side, so the rows past the span are searched.
    """
    count = _num(match.group(3))
    if count is None:
        return None
    end = _span_end(count, starts_at_zero=starts_at_zero)
    start = 0 if starts_at_zero else 1
    immediate = match.group(1) is not None
    if _after(match.group(2)):
        nxt = end + 1
        if not _fits(nxt):
            return None
        if immediate:
            return SeqFilter(seq=nxt, leading_count=count)
        return SeqFilter(seq_from=nxt, leading_count=count)
    if not _fits(start - 1):
        return None
    if immediate:
        return SeqFilter(seq=start - 1, leading_count=count)
    return SeqFilter(seq_to=start - 1, leading_count=count)


def _open_first(question: str) -> re.Match[str] | None:
    """The first N steps as the run so far, not as the anchor of after or before."""
    for match in _FIRST.finditer(question):
        if _ATTACHED_BEFORE.search(question[: match.start()]):
            continue
        if _ATTACHED_AFTER.search(question[match.end() :]):
            continue
        return match
    return None


def _span_before(question: str) -> str | None:
    """The N in "before step N" when the phrase names the run so far.

    "the step before N" and "right before step N" name one position, so they
    are left for the adjacent-step pattern.
    """
    for match in _BEFORE_STEP.finditer(question):
        if _RIGHT_BEFORE.search(question[: match.start()]):
            continue
        prefix = question[: match.start()].rstrip()
        at_sentence = prefix == "" or prefix[-1] in ".!?"
        if at_sentence or question[match.end() :].lstrip().startswith(","):
            return match.group(1)
    return None


def seq_filter_for(question: str, *, starts_at_zero: bool = False) -> SeqFilter | None:
    """The first position the question names, or None when it names none.

    `starts_at_zero` applies to "the first N steps": the last position is one
    below N when the stored positions start at 0.
    """
    if not question:
        return None
    between = _BETWEEN.search(question)
    if between:
        return _closed(between)
    spanned = _RANGE.search(question)
    if spanned:
        return _closed(spanned)
    through = _THROUGH.search(question)
    if through:
        return _upper(through)
    anchored = _FIRST_ANCHORED.search(question)
    if anchored:
        return _anchored_window(anchored)
    referenced = _ANCHORED_FIRST.search(question)
    if referenced:
        return _referenced_span(referenced, starts_at_zero=starts_at_zero)
    first = _open_first(question)
    if first:
        value = _num(first.group(1))
        if value is None:
            return None
        return SeqFilter(seq_to=value - 1 if starts_at_zero else value, leading_count=value)
    opened = _span_before(question)
    if opened is not None:
        value = _num(opened)
        if value is None:
            return None
        return SeqFilter(seq_to=value - 1)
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

"""A document's lines, as knowledge.get `lines` numbers them. Pure: no I/O.

`split_lines` is the one definition of a line: every surface that numbers a document's
lines counts them with it."""

from __future__ import annotations

from server.core.errors import ValidationError

LINES_MAX = 2_000  # not a setting: the bound on one range a read returns

LINES_PAST_TIME = (
    "knowledge.get reads lines of the document as it is now: send lines without "
    "revision or known_as_of"
)


def split_lines(text: str) -> list[str]:
    """`text` split on '\\n'. A '\\r' that ends a line belongs to its line break, not to
    the line; a text that ends with a line break has no empty last line; '' has no line.
    A '\\r' inside a line stays. Never `str.splitlines()`, which also splits on '\\v',
    '\\f', '\\x1c'-'\\x1e', '\\x85' and the Unicode line and paragraph separators."""
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    if "\r" not in text:  # one scan in C; the strip below costs about as much as the split
        return parts
    return [p[:-1] if p.endswith("\r") else p for p in parts]


def check_range(start: int, end: int) -> None:
    """ValidationError (422, reason `bad_lines`) for a range that ends before it starts or
    spans more than LINES_MAX lines."""
    if end < start:
        raise ValidationError("lines.end must be at least lines.start", reason="bad_lines")
    if end - start + 1 > LINES_MAX:
        raise ValidationError(
            f"lines asks for {end - start + 1} lines; one read returns at most {LINES_MAX}: "
            "read the rest with a next range",
            reason="bad_lines",
        )


def select_lines(text: str, start: int, end: int) -> tuple[str, int]:
    """Lines `start`..`end` (from 1, both included) of `text` joined with '\\n', and the
    text's line count. An `end` past the last line stops there; a `start` past it gives ''."""
    lines = split_lines(text)
    return "\n".join(lines[start - 1 : end]), len(lines)


__all__ = ["LINES_MAX", "LINES_PAST_TIME", "check_range", "select_lines", "split_lines"]

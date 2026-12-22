"""An answer's citation markers as numbers, and the list of the sources they number.

Loom checks every citation the answer writes and marks each verified or not. A verified
citation's marker becomes `[n]`, numbered by where the marker first appears; an
unverified one's marker is removed, so the answer never points at a source Loom could
not confirm. A fenced `sql` block is a citation too, but no marker: a verified statement
stays in the answer as written, its own evidence. Loom leaves a statement unverified when
the answer never ran it, so an unverified one is replaced by `UNCHECKED`, and the post
never shows a statement that did not run as its evidence.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Final

from loom.assistant import AssistantCitation

UNCHECKED: Final = "(A statement that could not be checked is left out.)"
_MONTHS: Final = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _month(date: str) -> str:
    """`date` as `Mon YYYY`; "" when it does not parse."""
    try:
        when = datetime.fromisoformat(date)
    except ValueError:
        return ""
    return f"{_MONTHS[when.month - 1]} {when.year}"


def _line(n: int, c: AssistantCitation) -> str:
    month = _month(c.date)
    return f"[{n}] {c.title or c.ref or c.text}" + (f" ({month})" if month else "")


def number(text: str, citations: Sequence[AssistantCitation]) -> tuple[str, str]:
    """`text` with its citation markers numbered or removed, and the numbered sources,
    one line each: `[n] <title or ref>`, then ` (<Mon YYYY>)` when the date parses."""
    for c in citations:
        if c.kind == "sql" and c.text and not c.verified:
            text = text.replace(c.text, UNCHECKED)
    markers = [c for c in citations if c.kind != "sql" and c.text]
    verified: dict[str, AssistantCitation] = {}
    for c in markers:
        if c.verified and c.text in text:
            verified.setdefault(c.text, c)
    for c in markers:
        if c.text not in verified:
            text = re.sub(" ?" + re.escape(c.text), "", text)
    ordered = sorted(verified.values(), key=lambda c: text.index(c.text))
    for n, c in enumerate(ordered, 1):
        text = text.replace(c.text, f"[{n}]")
    return text, "\n".join(_line(n, c) for n, c in enumerate(ordered, 1))

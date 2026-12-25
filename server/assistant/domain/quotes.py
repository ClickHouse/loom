"""Whether a quoted passage is in a text a read returned, compared in a folded form that
ignores Markdown and HTML markup, runs of whitespace and case, and the text a read
returned on one result node or one live call. Pure: the app layer decides which node a
quote is checked against."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any, Final

# A citation's quote verifies only at this folded length: long enough to say something,
# short enough to be a passage rather than a copy.
QUOTE_MIN_CHARS: Final = 20
QUOTE_MAX_CHARS: Final = 600
# The citation kinds that take a quote.
QUOTED_KINDS: Final = frozenset({"doc", "memory", "live"})
# The fields of a result node that hold text a read returned.
TEXT_FIELDS: Final = ("content", "text", "line", "body", "snippet", "excerpt", "content_excerpt")

# An HTML tag, a run of Markdown emphasis, heading, quote or table marks, or a Markdown
# link, whose label (group 1) is kept.
_MARKUP = re.compile(r"<[^>\n]{1,200}>|[*_`~#>|]+|\[([^\]\n]*)\]\([^)\n]*\)")
_SPACE = re.compile(r"\s+")


def fold(text: str) -> str:
    """`text` in the form quotes are compared in: NFKC-normalized, markup removed (a link
    keeps its label), each whitespace run one space, casefolded and stripped."""
    unmarked = _MARKUP.sub(lambda m: m.group(1) or " ", unicodedata.normalize("NFKC", text))
    return _SPACE.sub(" ", unmarked).casefold().strip()


def quote_in(quote: str, text: str) -> bool:
    """Whether `quote`, folded, is non-empty and a substring of `text` folded."""
    folded = fold(quote)
    return bool(folded) and folded in fold(text)


def quote_fits(quote: str) -> bool:
    """Whether `quote`, folded, is QUOTE_MIN_CHARS to QUOTE_MAX_CHARS long."""
    return QUOTE_MIN_CHARS <= len(fold(quote)) <= QUOTE_MAX_CHARS


def read_text(node: Mapping[str, Any]) -> str:
    """The text a read returned on one result node: each text field of TEXT_FIELDS, and a
    memory's `value` (a string, else its JSON), joined by newlines."""
    parts = [v for k in TEXT_FIELDS if isinstance(v := node.get(k), str)]
    if "value" in node:
        value = node["value"]
        parts.append(
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, sort_keys=True)
        )
    return "\n".join(parts)


def call_text(call: Mapping[str, Any]) -> str:
    """One live call's rows as text: each row's cells joined by a space, rows by newlines."""
    rows = call.get("rows")
    return "\n".join(
        " ".join(map(str, row.values())) if isinstance(row, Mapping) else str(row)
        for row in (rows if isinstance(rows, list) else ())
    )


__all__ = [
    "QUOTED_KINDS",
    "QUOTE_MAX_CHARS",
    "QUOTE_MIN_CHARS",
    "TEXT_FIELDS",
    "call_text",
    "fold",
    "quote_fits",
    "quote_in",
    "read_text",
]

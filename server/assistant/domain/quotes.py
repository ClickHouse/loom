"""The quote a citation carries: the folded length it verifies at, the citation kinds that
take one, and the text a read returned on one result node or one live call, which a quote
is checked against (`server.core.quotes.fold`). Pure: the app layer decides which node a
quote is checked against."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Final

from server.core.quotes import fold

# A citation's quote verifies only at this folded length: long enough to say something,
# short enough to be a passage rather than a copy.
QUOTE_MIN_CHARS: Final = 20
QUOTE_MAX_CHARS: Final = 600
# The citation kinds that take a quote.
QUOTED_KINDS: Final = frozenset({"doc", "memory", "live"})
# The fields of a result node that hold text a read returned.
TEXT_FIELDS: Final = ("content", "text", "line", "body", "snippet", "excerpt", "content_excerpt")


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
    """One live call's rows as text, one row a line (`_row_text`)."""
    rows = call.get("rows")
    return "\n".join(_row_text(row) for row in (rows if isinstance(rows, list) else ()))


def _row_text(row: Any) -> str:
    """A row's cells joined by a space: an object's values or a table row's entries; any
    other value as it reads."""
    if isinstance(row, Mapping):
        return " ".join(map(str, row.values()))
    if isinstance(row, list | tuple):
        return " ".join(map(str, row))
    return str(row)


__all__ = [
    "QUOTED_KINDS",
    "QUOTE_MAX_CHARS",
    "QUOTE_MIN_CHARS",
    "TEXT_FIELDS",
    "call_text",
    "quote_fits",
    "read_text",
]

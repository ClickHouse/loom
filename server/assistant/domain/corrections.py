"""Why a citation failed its check, in one table of fixed reasons, and the message an
answer's one correction turn sends the model: each failed citation or unknown name with
its reason. Host text with a fixed shape: it holds the answer's own failed citations and
names, each with a fixed reason, and nothing else a read returned. Pure."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Literal

from server.assistant.domain.quotes import QUOTE_MAX_CHARS, QUOTE_MIN_CHARS

Failure = Literal[
    "not_read",
    "section_not_returned",
    "quote_not_found",
    "quote_length",
    "quote_required",
    "span_not_found",
    "live_not_run",
    "live_ambiguous",
    "sql_ambiguous",
    "params_ambiguous",
]
REASON_TEXT: Final[Mapping[Failure, str]] = {
    "not_read": "this answer did not read this source",
    "section_not_returned": "the source was read, but no result returned this section",
    "quote_not_found": "the quote is not in the text this answer read",
    "quote_length": f"a quote must be {QUOTE_MIN_CHARS} to {QUOTE_MAX_CHARS} characters",
    "quote_required": "this answer requires a quote on every doc, memory and live citation",
    # A provider citation span whose quoted text is not in the blocks it names.
    "span_not_found": "the cited text is not in what this answer read",
    "live_not_run": "this answer ran no such live operation",
    "live_ambiguous": "the live citation is ambiguous",
    "sql_ambiguous": (
        "this SQL ran more than once with different document sets; cite the statement the "
        "result returned, comment lines included"
    ),
    "params_ambiguous": (
        "this statement ran more than once with different parameters, which its text does not "
        "show; count them in one call"
    ),
}
UNKNOWN_NAME_TEXT: Final = "not an operation or setting this build serves or documents"
# The most items one correction message lists, and how much of a citation each shows.
MAX_LINES: Final = 20
CITED_CHARS: Final = 300
_LEAD: Final = "Some citations or names in your answer could not be checked."
_READ_AGAIN: Final = (
    "Write the whole answer again: fix or remove each item below. You may first read what "
    "you have not read yet; a repeated read is refused."
)
# For a correction turn with no turn or tool call left to read in.
_NO_READ: Final = (
    "Write the whole answer again from what you have read, calling no tool: fix or remove "
    "each item below."
)


def message(
    failures: Sequence[tuple[str, Failure]], unknown_names: Sequence[str], *, reads: bool = True
) -> str:
    """The correction turn's message: the lead, which invites the model to read what it
    has not read yet when it `reads`, then one line per failed citation (its text, cut to
    CITED_CHARS, and its reason) and per unknown name, at most MAX_LINES, then how many
    more were left out."""
    items = [f"- {text[:CITED_CHARS]}: {REASON_TEXT[failure]}" for text, failure in failures]
    items += [f"- `{name}`: {UNKNOWN_NAME_TEXT}" for name in unknown_names]
    lines = [f"{_LEAD} {_READ_AGAIN if reads else _NO_READ}", *items[:MAX_LINES]]
    if len(items) > MAX_LINES:
        lines.append(f"- and {len(items) - MAX_LINES} more")
    return "\n".join(lines)


__all__ = ["CITED_CHARS", "MAX_LINES", "REASON_TEXT", "UNKNOWN_NAME_TEXT", "Failure", "message"]

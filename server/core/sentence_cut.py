"""The first sentence of a docstring or description, and how a text cut to a length ends.

The reference pages and the worker registry take their sentences from `first_sentence`,
and the TypeScript SDK cuts a field's comment with `shorten`. The compact MCP shapes
(`server/transport/mcp_schemas.py`) and a ClickHouse setting's description
(`server/code/domain/index/setting_facts.py`) cut at their own lengths: both find the
stops that end a sentence with `stops` and end a cut with `cut_end`, and the compact
shapes ask `unfinished` whether a text may end at a clause. Pure: no I/O.
"""

from __future__ import annotations

import re

# What a cut never ends on: punctuation, and a bracket that opens around what the cut drops.
_DROP = ".,;:—-/([ "
# "e.g." or "i.e." as the last word of a cut, its own full stop dropped.
_INTRODUCER = re.compile(r"(?:^|(?<=[ (\[]))(?:[eE]\.g|[iI]\.e)$")
# A full stop before a space, except the stop of "e.g." or "i.e.", which never ends a
# sentence ("etc." may), and the last dot of "...".
_STOP = re.compile(r"(?<![eE]\.g)(?<![iI]\.e)(?<!\.\.)\. ")


def stops(text: str) -> list[int]:
    """The index of each full stop of `text` that ends a sentence another follows: a stop
    before a space, except the stop of "e.g." or "i.e.", the last dot of "..." and a stop
    inside a code span. A `text` whose backticks do not pair has no span."""
    spans = not text.count("`") % 2
    return [
        m.start() for m in _STOP.finditer(text) if not (spans and text.count("`", 0, m.start()) % 2)
    ]


def unfinished(head: str, text: str) -> bool:
    """Whether `head`, the start of `text` up to some place, ends where no text may: inside
    a code span, or on an "e.g." or "i.e." that then introduces nothing."""
    inside = head.count("`") % 2 and not text.count("`") % 2
    return bool(inside or _INTRODUCER.search(head.rstrip(_DROP)))


def cut_end(head: str, text: str) -> str:
    """`head`, the start of `text` up to a cut, as it ends before the "…" of the cut:
    before a code span the cut falls inside, without trailing punctuation (any of
    `.,;:—-/`, so a full stop before the cut goes too) or a bracket that opens there, and
    without an "e.g." or "i.e." it then ends on, which goes with the punctuation and the
    bracket before it: without its stop the abbreviation is misspelt, and it introduces
    nothing. A `text` whose backticks do not pair has no span to end before."""
    if head.count("`") % 2 and not text.count("`") % 2:
        # Half a span would pair its backtick with the next one on the page.
        head = head[: head.rfind("`")]
    head = head.rstrip(_DROP)
    if _INTRODUCER.search(head):
        head = head[:-3].rstrip(_DROP)
    return head


def shorten(text: str, limit: int) -> str:
    """`text` if it fits in `limit` characters, else the words from its start that fit,
    ended as a cut ends (`cut_end`), plus "…".
    The last word of the first `limit - 1` characters, which leave room for the "…", is
    kept only when a space or one of `,;:` follows it: a word that ends at the limit, or
    before another character such as a full stop, is dropped, and a text with no space
    in those characters keeps them all."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    if text[limit - 1] not in " ,;:":  # a word that ends at a space or punctuation fits
        head = head.rsplit(" ", 1)[0]  # the slice ends inside a word: drop that word
    return cut_end(head, text) + "…"


def first_sentence(text: str | None, limit: int = 200) -> str:
    """The first sentence of a docstring or description, on one line."""
    if not text:
        return ""
    para = " ".join(text.strip().split("\n\n")[0].split())
    # Not after "e.g." or "i.e.", which never end a sentence ("etc." may).
    m = re.search(r"(?<!\.\.)(?<![eE]\.g\.)(?<![iI]\.e\.)(?<=[.!?])\s+(?=[A-Z`*(])", para)
    sentence = para[: m.start()] if m else para
    sentence = sentence.replace("**", "")
    return shorten(sentence, limit)

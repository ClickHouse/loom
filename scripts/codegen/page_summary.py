"""The first sentence of a docstring or description, and its cut to a length.

The reference pages take their sentences from `first_sentence` (`docs_reference`), and the
TypeScript SDK cuts a field's comment with `shorten` (`sdk_ts_gen`). The server cannot
import this package: `server/workers/registry.py` keeps a copy of the rule for the status
route, and tests/unit/test_worker_registry_rows.py holds the two together.
"""

from __future__ import annotations

import re

# "e.g." or "i.e." as the last word of a cut, its own full stop dropped.
_INTRODUCER = re.compile(r"(?:^|(?<=[ (\[]))(?:[eE]\.g|[iI]\.e)$")


def shorten(text: str, limit: int) -> str:
    """`text` if it fits in `limit` characters, else the words from its start that fit,
    ending before a code span the cut falls inside and before the bracket that opens
    around it, trailing punctuation dropped, plus "…". Trailing punctuation is any of
    `.,;:—-/`: a full stop before the cut goes too. An "e.g." or "i.e." the cut ends on
    goes with what it introduced, and with the bracket it opens in: without its stop it
    is misspelt, and it introduces nothing.
    The last word of the first `limit - 1` characters, which leave room for the "…", is
    kept only when a space or one of `,;:` follows it: a word that ends at the limit, or
    before another character such as a full stop, is dropped, and a text with no space
    in those characters keeps them all. A `text` whose backticks do not pair is cut by
    words alone."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    if text[limit - 1] not in " ,;:":  # a word that ends at a space or punctuation fits
        head = head.rsplit(" ", 1)[0]  # the slice ends inside a word: drop that word
    drop = ".,;:—-/ "
    if head.count("`") % 2 and not text.count("`") % 2:
        # Half a span would pair its backtick with the next one on the page.
        head, drop = head[: head.rfind("`")], drop + "(["
    head = head.rstrip(drop)
    if _INTRODUCER.search(head):
        head = head[:-3].rstrip(drop + "([")
    return head + "…"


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

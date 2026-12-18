"""The document-set filter of a search over `loom.chunks`: which chunks a request keeps by
their text, and the terms a statement filters them by. Its text is a literal string
(`contains`), matched anywhere or only as a whole identifier (`contains_whole`). Pure:
no I/O.

An identifier character is an ASCII letter, a digit, `_` or `-`, and also `.` or `:`
when a letter or digit follows it. A literal matched as a whole identifier does not
continue into one on either side: `x-ab-12` is whole in `see (x-ab-12).` and not in
`x-ab-123`, `xx-ab-12` or `x-ab-12.5`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from server.knowledge.domain.search_match import inner_tokens

# A chunk holds the needle when its lower-case text does, so the match ignores case and
# ClickHouse folds both sides. The needle is a bound parameter.
HOLDS_NEEDLE = "position(content_lc, lowerUTF8({needle:String})) > 0"
# The needle's whole inner tokens: a text that holds the needle holds each, so a part
# that has the text index is pruned by them.
_HOLDS_INNER = "hasAllTokens(content_lc, {inner:Array(String)})"
# The needle as a whole identifier, between the bounds `whole_identifier_bounds` gives.
# ClickHouse lowers and escapes the needle, so its letters fold as in HOLDS_NEEDLE.
WHOLE_MATCH = (
    "match(content_lc, concat({whole_l:String}, "
    "regexpQuoteMeta(lowerUTF8({needle:String})), {whole_r:String}))"
)

# RE2 has no lookbehind, so a left bound consumes the character before the needle. The
# text is lower case, so the classes are too.
# Before a letter or digit, '.' and ':' are identifier characters as well.
_LEFT_AFTER_ALNUM = r"(?:^|[^a-z0-9_.:-])"
_LEFT_AFTER_OTHER = r"(?:^|[^a-z0-9_-])"
# After a needle that ends in an identifier character: no identifier character follows,
# and a '.' or ':' that follows is not followed by a letter or digit.
_RIGHT_AFTER_WORD = r"(?:$|[^a-z0-9_.:-]|[.:](?:$|[^a-z0-9]))"
# After a needle that ends in '.' or ':', which is an identifier character only when a
# letter or digit follows it.
_RIGHT_AFTER_DOT = r"(?:$|[^a-z0-9])"


@dataclass(frozen=True)
class DocSetFilter:
    """What a request keeps of its scope's chunks by their text."""

    # Only chunks whose text holds this string, in any case; None = no such filter.
    contains: str | None = None
    # With `contains`: only where the string does not continue into an identifier
    # character on either side. Without it, no effect.
    contains_whole: bool = False


def _alnum(ch: str) -> bool:
    # Only ASCII: a non-ASCII letter is no identifier character.
    return ch.isascii() and ch.isalnum()


def whole_identifier_bounds(needle: str) -> tuple[str, str]:
    """The RE2 patterns that must hold before and after `needle` for it to match as a
    whole identifier in lower-case text.

    A first character that is no identifier character (a parenthesis, a space, a
    non-ASCII letter, a '.' or ':' the needle does not follow with a letter or digit)
    has nothing to continue, and its left bound is ''. A last '.' or ':' is one when the
    text puts a letter or digit after it, so its right bound always refuses one; any
    other last character that is no identifier character gets ''."""
    first, last = needle[0], needle[-1]
    if _alnum(first):
        left = _LEFT_AFTER_ALNUM
    elif first in "_-" or (first in ".:" and len(needle) > 1 and _alnum(needle[1])):
        left = _LEFT_AFTER_OTHER
    else:
        left = ""
    if _alnum(last) or last in "_-":
        right = _RIGHT_AFTER_WORD
    elif last in ".:":
        right = _RIGHT_AFTER_DOT
    else:
        right = ""
    return left, right


def whole_identifier_regex(needle: str) -> str:
    """A Python `re` pattern that finds `needle` as a whole identifier in text lowered by
    `str.lower()`, under the bounds the SQL term uses."""
    left, right = whole_identifier_bounds(needle)
    return left + re.escape(needle.lower()) + right


def docset_sql(f: DocSetFilter) -> tuple[list[str], dict[str, Any]]:
    """The terms that keep the chunks `f` keeps, with their parameters; ([], {}) when it
    keeps every chunk. Every value is a bound parameter.

    The inner-token guard comes first, so a part that has the text index is pruned and
    a part without it reads `content_lc` of the scope. The whole-identifier match comes
    after the position term, and is left out when neither edge of the needle can
    continue, where it keeps what the position term keeps."""
    if f.contains is None:
        return [], {}
    inner = inner_tokens(f.contains)
    where = [_HOLDS_INNER, HOLDS_NEEDLE] if inner else [HOLDS_NEEDLE]
    params: dict[str, Any] = {"needle": f.contains}
    if inner:
        params["inner"] = inner
    if f.contains_whole:
        left, right = whole_identifier_bounds(f.contains)
        if left or right:
            where.append(WHOLE_MATCH)
            params |= {"whole_l": left, "whole_r": right}
    return where, params

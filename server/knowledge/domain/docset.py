"""The document-set filter of a search over `loom.chunks`: which chunks a request keeps by
their text, and the terms a statement filters them by. Its text is a literal string
(`contains`), matched anywhere or only as a whole identifier (`contains_whole`). The
literal leg of a fused search matches the query's identifiers the same way
(`literal_any`). Pure: no I/O.

An identifier character is an ASCII letter, a digit, `_` or `-`, and also `.` or `:`
when a letter or digit follows it. A literal matched as a whole identifier does not
continue into one on either side: `x-ab-12` is whole in `see (x-ab-12).` and not in
`x-ab-123`, `xx-ab-12` or `x-ab-12.5`.

Its facets keep the items holding a live facet value that matches each condition: one of
a set of canonical values, a typed value within a range, or any value (`facet_sql`).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from server.core import bm25
from server.knowledge.domain.item_links import FACET_TABLE
from server.knowledge.domain.search_match import inner_tokens


def _holds(p: str = "") -> str:
    # A chunk holds the needle when its lower-case text does, so the match ignores case
    # and ClickHouse folds both sides. The needle is a bound parameter.
    return f"position(content_lc, lowerUTF8({{{p}needle:String}})) > 0"


def _holds_tokens(p: str = "") -> str:
    # Tokens a text that holds the needle holds too, so a part that has the text index is
    # pruned by them.
    return f"hasAllTokens(content_lc, {{{p}inner:Array(String)}})"


def _whole_match(p: str = "") -> str:
    # The needle as a whole identifier, between the bounds `whole_identifier_bounds`
    # gives. ClickHouse lowers and escapes the needle, so its letters fold as in `_holds`.
    return (
        f"match(content_lc, concat({{{p}whole_l:String}}, "
        f"regexpQuoteMeta(lowerUTF8({{{p}needle:String}})), {{{p}whole_r:String}}))"
    )


HOLDS_NEEDLE = _holds()
WHOLE_MATCH = _whole_match()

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


# The typed column a facet range compares: '' for an equality or set condition.
RangeColumn = Literal["", "value_number", "value_time", "value_version"]
# A range bound in its column's type: seconds or a number, a UTC instant, version parts.
FacetBound = float | datetime | tuple[int, ...]


@dataclass(frozen=True)
class FacetPredicate:
    """One facet condition: the items holding a live value of `field` among `values`
    (canonical texts), or, for a range, one whose typed `column` lies within `lo` and `hi`;
    with neither, any live value of `field`. A value's type is among `types` when it names
    any (a range always does). With `negate`, the items holding no such value."""

    field: str
    values: tuple[str, ...] = ()
    column: RangeColumn = ""
    types: tuple[str, ...] = ()
    lo: FacetBound | None = None
    hi: FacetBound | None = None
    # `>` and `<` in place of `>=` and `<=`.
    lo_strict: bool = False
    hi_strict: bool = False
    negate: bool = False

    @property
    def by_value(self) -> bool:
        """Whether it keeps items by the value they hold, not only by holding one."""
        return bool(self.values or self.column)


@dataclass(frozen=True)
class DocSetFilter:
    """What a request keeps of its scope's chunks by their text and facets."""

    # Only chunks whose text holds this string, in any case; None = no such filter.
    contains: str | None = None
    # With `contains`: only where the string does not continue into an identifier
    # character on either side. Without it, no effect.
    contains_whole: bool = False
    # Only chunks of items every one of these facet conditions keeps; () = no such filter.
    facets: tuple[FacetPredicate, ...] = ()


@dataclass(frozen=True, slots=True)
class DocSetRow:
    """One document of a named set as a statement reads it: its address and what it is
    known by, never its text. Times are UTC epoch seconds, None when unknown."""

    # The address it is served at: a mirrored copy's original address.
    source_uri: str
    title: str
    tags: tuple[str, ...]
    source_link: str
    dated_at: int | None
    created_at: int | None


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
    continue, where it keeps what the position term keeps. The facet terms come last,
    under the statement's `{org:String}` and `{nss:Array(String)}`."""
    where: list[str] = []
    params: dict[str, Any] = {}
    if f.contains is not None:
        where, params = _needle_terms(f.contains, inner_tokens(f.contains), whole=f.contains_whole)
    terms, bound = facet_sql(f.facets)
    return where + terms, params | bound


# The ClickHouse type each range column's bounds are bound as.
_RANGE_TYPE: Final = {
    "value_number": "Float64",
    "value_time": "DateTime64(3, 'UTC')",
    "value_version": "Array(UInt32)",
}


def _bound_value(bound: FacetBound) -> Any:
    # An instant keeps its milliseconds, which a bound datetime would lose.
    if isinstance(bound, datetime):
        return f"{bound:%Y-%m-%d %H:%M:%S}.{bound.microsecond // 1000:03d}"
    return list(bound) if isinstance(bound, tuple) else float(bound)


def facet_sql(preds: Sequence[FacetPredicate]) -> tuple[list[str], dict[str, Any]]:
    """One term per predicate over the statement's `(namespace, source_uri)`: a key range
    read of the live facet rows of the statement's `{org:String}` and
    `{nss:Array(String)}`, which the statement binds. The predicates are numbered in field
    order, so one request always binds the same parameter names (`fct<i>_*`)."""
    where: list[str] = []
    params: dict[str, Any] = {}
    for i, p in enumerate(sorted(preds, key=lambda p: p.field)):
        name = f"fct{i}_"
        terms = [f"field = {{{name}f:String}}", "removed = 0"]
        params[f"{name}f"] = p.field
        if p.types:
            # An Enum8 compared by its name.
            terms.append(f"toString(value_type) IN {{{name}t:Array(String)}}")
            params[f"{name}t"] = list(p.types)
        if p.column:
            typed = _RANGE_TYPE[p.column]
            for bound, strict, side, op in (
                (p.lo, p.lo_strict, "lo", ">"),
                (p.hi, p.hi_strict, "hi", "<"),
            ):
                if bound is not None:
                    terms.append(f"{p.column} {op}{'' if strict else '='} {{{name}{side}:{typed}}}")
                    params[f"{name}{side}"] = _bound_value(bound)
        elif p.values:
            terms.append(f"value IN {{{name}v:Array(String)}}")
            params[f"{name}v"] = list(p.values)
        held = (
            f"SELECT namespace, source_uri FROM {FACET_TABLE} FINAL "
            "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND "
            + " AND ".join(terms)
        )
        where.append(f"(namespace, source_uri) {'NOT IN' if p.negate else 'IN'} ({held})")
    return where, params


def _needle_terms(
    needle: str, tokens: list[str], *, whole: bool, p: str = ""
) -> tuple[list[str], dict[str, Any]]:
    """The terms of `needle`: the guard on `tokens` (none without one), the position term
    and, when `whole`, the bounded match; each parameter named `{p}<name>`."""
    where = [_holds_tokens(p), _holds(p)] if tokens else [_holds(p)]
    params: dict[str, Any] = {f"{p}needle": needle}
    if tokens:
        params[f"{p}inner"] = tokens
    if whole:
        left, right = whole_identifier_bounds(needle)
        if left or right:
            where.append(_whole_match(p))
            params |= {f"{p}whole_l": left, f"{p}whole_r": right}
    return where, params


def literal_tokens(term: str) -> list[str]:
    """The tokens of the text index that every text holding `term` as a whole identifier
    holds: its inner tokens, or with none its first and last runs of ASCII letters and
    digits that reach the term's edges. A whole match puts no identifier character
    beside such a run, so `splitByNonAlpha` ends the text's token there too, unless the
    text puts `~` or a non-ASCII character against the term: the literal leg then
    misses that chunk, which the other legs still rank. [] for a term with neither."""
    if inner := inner_tokens(term):
        return inner
    cuts = [at for at, ch in enumerate(term) if bm25.is_separator(ch)]
    # A term that starts or ends with a separator has no run at that edge.
    head, tail = (term[: cuts[0]], term[cuts[-1] + 1 :]) if cuts else (term, term)
    edges = (run.lower() for run in (head, tail) if run.isascii() and run.isalnum())
    return list(dict.fromkeys(edges))


def literal_any(terms: Sequence[str]) -> tuple[str, dict[str, Any]]:
    """One OR of whole-identifier matches, one arm per term of `terms`, each guarded by
    its `literal_tokens`, with its parameters named `lit<i>_*`. Every term is a bound
    parameter."""
    arms: list[str] = []
    params: dict[str, Any] = {}
    for i, term in enumerate(terms):
        where, bound = _needle_terms(term, literal_tokens(term), whole=True, p=f"lit{i}_")
        arms.append("(" + " AND ".join(where) + ")")
        params |= bound
    return "(" + " OR ".join(arms) + ")", params

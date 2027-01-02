"""Keep the function that builds a formatted value ahead of an unrelated namesake."""

from __future__ import annotations

import re

from server.code.app.search.rust_evidence import (
    _ASSOCIATED,
    _function,
    _outline,
    _Pool,
    _question,
)
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.units import CodeUnit, budget_units


def _string_conversion(pool: _Pool, owner: str, method: str) -> CodeUnit | None:
    """Follow a public constructor that directly forwards its input to FromStr."""
    entry = pool.one(f"{owner}::{method}")
    if (
        not entry
        or pool.conflicts(owner, method, entry)
        or not re.fullmatch(
            rf"pub fn {method}\((\w+): *&str\) *-> *Result<(?:{owner}|Self), *[\w:]+> *"
            rf"\{{ *(?:Self|{owner})::from_str\(\1\) *\}}",
            " ".join(_function(entry).split()),
        )
    ):
        return None
    block = pool.one(f"{owner}::impl FromStr")
    if (
        not block
        or not _outline(block, rf"\s*impl (?:(?:std|core)::str::)?FromStr for {owner}\s*\{{")
        or not (target := pool.member(block, owner, "from_str"))
    ):
        return None
    return target


def _parsed_value(pool: _Pool, owner: str, conversion: CodeUnit) -> CodeUnit | None:
    """A tuple binding shadows a same-named function only after its initializer."""
    code = " ".join(_function(conversion).split())
    # Allow trimming the input, but no earlier bindings that could redirect the call.
    match = re.fullmatch(
        r"fn from_str\((\w+): *&str\) *-> *Result<Self, *Self::Err> *\{ *"
        r"(?:let \1 *= *\1\.trim(?:_start|_end)?(?:_matches)?\( *\) *; *)?"
        r"let \((\w+)(?:, *\w+)+\) *= *([a-z_]\w*)\(\1\)\?; *(.*?) *Ok\(\2\) *}",
        code,
    )
    if not match:
        return None
    argument, binding, name, checks = match.groups()
    if (
        argument == name
        or re.search(rf"\b(?:{binding}|Ok)\b|\w\s*!\s*[(\[{{]|\breturn\b(?! Err\()", checks)
        or not (helper := pool.one(name, conversion.path))
        or not (helper.end_line < conversion.start_line or conversion.end_line < helper.start_line)
        or not re.match(
            rf"fn {name}\(\w+: *&str\) *-> *Result<\({owner},",
            " ".join(_function(helper).split()),
        )
    ):
        return None
    return helper


def include_parsed_value(
    st: _SearchState, placed: list[CodeUnit], duplicates: list[CodeUnit], query: str
) -> list[CodeUnit]:
    """Keep both formatters and their order. Only the last namesake can move."""
    group = st.body_group
    if len(group) != 2 or len(placed) <= _FIRST_PAGE:
        return placed
    page = placed[:_FIRST_PAGE]
    formatters = [u for u in page if u.unit_id in group and u.symbol.endswith("::fmt")]
    if len(formatters) != 2:
        return placed
    calls = list(dict.fromkeys(_ASSOCIATED.findall(_question(query))))
    if len(calls) != 2 or calls[0][1] != calls[1][1]:
        return placed
    last = page[-1]
    owner, _, method = last.symbol.rpartition("::")
    other = owner.rpartition("::")[2]
    if (
        method != calls[0][1]
        or last.kind != "function"
        or not re.fullmatch(r"[A-Z]\w*", other)
        or re.search(rf"\b{other}\b", query)
        or last.unit_id in group
    ):
        return placed
    pool = _Pool(placed[0], placed + duplicates)
    if pool.one(f"{other}::{method}") is not last:
        return placed
    matches = [
        helper
        for typ, called in calls
        if (conversion := _string_conversion(pool, typ, called))
        and (helper := _parsed_value(pool, typ, conversion))
    ]
    if len(matches) != 1:
        return placed
    helper = matches[0]
    if helper.via != "both" or helper not in placed[_FIRST_PAGE:_POOL_KEEP]:
        return placed
    # Both card-only and short pages keep the space reserved for the other results.
    candidate = helper.model_copy(update={"score": last.score})
    if budget_units([candidate], 0, bodies="none")[1] > budget_units([last], 0, bodies="none")[1]:
        return placed
    order = placed.copy()
    i = placed.index(helper)
    order[_FIRST_PAGE - 1] = candidate
    order[i] = last.model_copy(update={"score": helper.score})
    from server.code.app.search.function_question import group_subject

    # A setup call leaves the formatter pair in charge of a short page.
    # If the request also names a constructor, preserve the type and
    # constructor with the formatters before budgeting their helper.
    if not group_subject(st.group_question or query, page[:-1], group):
        entries = [pool.one(f"{typ}::{called}") for typ, called in calls]
        entries.extend(pool.one(typ) for typ, _ in calls)
        st.body_group = tuple(
            u.unit_id
            for u in page[:-1]
            if u.unit_id in group or any(u is entry for entry in entries)
        )
    st.supporting_ids += (candidate.unit_id,)
    return order

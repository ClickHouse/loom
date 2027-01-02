"""Use the rest of a ranked function when it decides the requested result."""

from __future__ import annotations

import re

from server.code.app.search.priors import _source_mention, is_generated_file
from server.code.app.search.ranked_python import adjacent_source
from server.code.app.search.related_methods import _eligible
from server.code.app.search.script_evidence import _MAX_BODY, _MAX_UNITS, _NON_CODE, _production
from server.code.app.search.script_options import _FUNCTION_HEAD, _option_names, _parameters
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.units import CodeUnit, budget_units

_READ = re.compile(r"(?<![\w$.])([a-zA-Z_$][\w$]*)\.([a-zA-Z_$][\w$]*)")
_CONDITION = re.compile(r"\bif\s*\(([^{};\n]{1,256})\)\s*\{")


def _extension(st: _SearchState, ranked: list[CodeUnit], hit: CodeUnit) -> CodeUnit | None:
    pieces = [
        u for u in st.repeated_units if u.path == hit.path and unnumbered(u.symbol) == hit.symbol
    ]
    if not pieces or hit.body.startswith(continuation_prefixes()):
        return None
    ids = st.ranked_symbols.get(hit.unit_id)
    if not ids or len(ids) != 1 or not ids[0]:
        return None
    if (
        any(
            not u.unit_id or u.symbol != hit.symbol or st.ranked_symbols.get(u.unit_id) != ids
            for u in pieces
        )
        or len({u.unit_id for u in [hit, *pieces]}) != 1 + len(pieces)
        or any(u.path == hit.path and unnumbered(u.symbol) == hit.symbol for u in ranked[1:])
    ):
        return None
    source = adjacent_source(hit, pieces)
    if not source or not source.startswith(hit.body) or len(source) > _MAX_BODY:
        return None
    return hit.model_copy(
        update={
            "end_line": max(u.end_line for u in pieces),
            "granularity": "window",
            "body": source,
        }
    )


def _option_branch(hit: CodeUnit, source: str, keys: set[str]) -> str:
    """Return the source from the first later check of a supplied option."""
    if not keys or not _production(hit):
        return ""
    # Mask literals across the boundary. Comment text in a later piece
    # can otherwise look like a decision on the input.
    text = _NON_CODE.sub(lambda match: " " * len(match[0]), source)
    first, rest = text[: len(hit.body)], text[len(hit.body) :]
    if not (signature := _FUNCTION_HEAD.match(first)):
        return ""
    arguments = set(_parameters(signature[0]))
    if not 1 <= len(arguments) <= 16:
        return ""
    reads = set(_READ.findall(first))
    body = text[signature.end() :]
    for owner in tuple(arguments):
        escaped = re.escape(owner)
        # Nested parameters and local declarations can shadow the outer
        # options object without assigning to it.
        if re.search(
            rf"(?<![\w$.]){escaped}\s*=(?!=)|\b(?:var|let|const)\s+{escaped}\b|"
            rf"\b(?:function\s*[\w$]*|catch)\s*\([^(){{}}]*\b{escaped}\b|"
            rf"\([^(){{}}]*\b{escaped}\b[^(){{}}]*\)\s*=>",
            body,
        ):
            arguments.discard(owner)
    for test in _CONDITION.finditer(rest):
        for owner, name in _READ.findall(test[1]):
            if name in keys and owner in arguments and (owner, name) in reads:
                return rest[test.start() :]
    return ""


def fit_continuation(
    st: _SearchState, ranked: list[CodeUnit], question: str, budget: int
) -> tuple[list[CodeUnit], int] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = st.result.units
    if not st.repeated_units or not 1 <= len(page) <= _FIRST_PAGE or not ranked:
        return None
    hit = page[0]
    if (
        hit.kind != "function"
        or not hit.symbol
        or not hit.unit_id
        or not hit.body
        or hit != ranked[0]
        or unnumbered(hit.symbol) != hit.symbol
        or len(ranked) + len(st.repeated_units) > _MAX_UNITS
        or st.imported_id
        or st.supporting_ids
        or st.definition_rows
        or (st.result.budget is not None and not st.result.budget.allows(1))
        or not _source_mention(hit.path)
        or is_generated_file(hit.path)
        or len(question) > 2048
    ):
        return None
    query = " ".join(question.split())
    if (
        not _eligible(st, ranked, query)
        or not asks_for_behavior_source(query)
        or not group_subject(query, page, (hit.unit_id,))
        or not (whole := _extension(st, ranked, hit))
    ):
        return None
    keys = _option_names(query)
    decisions = _option_branch(hit, whole.body, keys)
    if not decisions and not re.search(
        rf"(?<![\w$.:\>]){re.escape(bare_name(hit.symbol))}\s*\(", query
    ):
        return None
    proposed, cost = budget_units([whole, *page[1:]], budget)
    if len(proposed) != len(page) or proposed[0] != whole:
        return None
    # A helper used in the decision can supply the result even if it
    # never reads the option itself.
    mentioned = set(re.findall(r"[\w$]+", " ".join((query, hit.body, decisions))))
    for before, after in zip(page[1:], proposed[1:], strict=True):
        if before == after:
            continue
        # Keep every independently requested body. A direct call alone
        # can use spare room, but cannot displace another result.
        if (
            not decisions
            or not before.body
            or not after.elided
            or before.path == hit.path
            or before.granularity != "unit"
            or bare_name(unnumbered(before.symbol)) in mentioned
            or any(key in before.body for key in keys)
        ):
            return None
    return proposed, cost

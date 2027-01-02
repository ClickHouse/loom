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
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens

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


def _option_branch(hit: CodeUnit, source: str, keys: set[str], query: str) -> set[int]:
    """Find a later check of the same option in the named script operation."""
    if not keys or not _production(hit):
        return set()
    calls = re.findall(r"(?<![\w$])([a-zA-Z_$][\w$]*)(?:\s*\(|\s+with\s*\{)", query)
    if len(calls) != 1 or not re.match(
        rf"^{re.escape(calls[0])}(?:$|[A-Z_$])", bare_name(hit.symbol)
    ):
        return set()
    # Mask literals across the boundary. Comment text in a later piece
    # can otherwise look like a decision on the input.
    text = _NON_CODE.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), source)
    first, rest = text[: len(hit.body)], text[len(hit.body) :]
    if not (signature := _FUNCTION_HEAD.match(first)):
        return set()
    arguments = set(_parameters(signature[0]))
    if not 1 <= len(arguments) <= 16:
        return set()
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
                return _decision_lines(text, len(first) + test.start(), test[1], owner, keys)
    return set()


def _decision_lines(text: str, offset: int, test: str, owner: str, keys: set[str]) -> set[int]:
    """Keep the branch to the end, plus reads and declarations it depends on."""
    names = set(re.findall(r"[\w$]+", test))
    start = text.count("\n", 0, offset)
    return {
        i
        for i, line in enumerate(text.split("\n"))
        if i >= start
        or any(var == owner and key in keys for var, key in _READ.findall(line))
        or any(name in names for name in re.findall(r"\b(?:var|let|const)\s+([\w$]+)", line))
    }


def _preview(whole: CodeUnit, hit: CodeUnit, lines: set[int], limit: int) -> CodeUnit | None:
    """Keep every line already visible. Mark any gaps before the later branch."""
    rows = whole.body.splitlines(keepends=True)
    if len(rows) != whole.end_line - whole.start_line + 1 or len(rows) > 512:
        return None
    head = hit.end_line - hit.start_line + 1
    numbered = [f"{whole.start_line + i}\t{line}" for i, line in enumerate(rows)]
    preview = whole.model_copy(
        update={"granularity": "preview", "next": f"code.symbol name={whole.symbol}"}
    )
    # Fill backwards from the branch without fitting the whole page for each line.
    low, high = head, len(rows)
    best = ""
    while low <= high:
        at = (low + high) // 2
        body = "".join(s for i, s in enumerate(numbered) if i < head or i in lines or i >= at)
        if estimate_unit_tokens(preview, body=body) <= limit:
            high, best = at - 1, body
        else:
            low = at + 1
    return preview.model_copy(update={"body": best}) if best else None


def _keep(page: list[CodeUnit], whole: CodeUnit, query: str, keys: set[str]) -> tuple[int, ...]:
    # A helper can supply a value before the test or inside a template
    # expression. Masking literals would hide those uses.
    mentioned = set(re.findall(r"[\w$]+", query + " " + whole.body))
    return tuple(
        i
        for i, u in enumerate(page)
        if u.body
        and (
            u.path == whole.path
            or u.granularity != "unit"
            or bare_name(unnumbered(u.symbol)) in mentioned
            or any(key in u.body for key in keys)
        )
    )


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
    decisions = _option_branch(hit, whole.body, keys, query)
    if not decisions and not re.search(
        rf"(?<![\w$.:\>]){re.escape(bare_name(hit.symbol))}\s*\(", query
    ):
        return None
    keep = _keep(page, whole, query, keys) if decisions else tuple(range(len(page)))
    proposed, cost = budget_units([whole, *page[1:]], budget, body_group=keep)
    if (
        len(proposed) == len(page)
        and proposed[0] == whole
        and all(page[i] == proposed[i] for i in keep if i)
    ):
        return proposed, cost
    if (
        not decisions
        or len(keep) < 2
        or not any(u.body and i not in keep for i, u in enumerate(page))
    ):
        return None
    cards, _ = budget_units(page, 0, bodies="none")
    rest = [page[i] if i in keep else cards[i] for i in range(1, len(page))]
    spent = sum(map(estimate_unit_tokens, rest))
    if preview := _preview(whole, hit, decisions, budget - spent):
        return [preview, *rest], spent + estimate_unit_tokens(preview)
    return None

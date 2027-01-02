"""Use the rest of a ranked function when it decides the requested result."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from server.code.app.search.priors import (
    _BENCH_INTENT,
    _source_mention,
    is_generated_file,
)
from server.code.app.search.ranked_python import adjacent_source
from server.code.app.search.related_methods import _eligible
from server.code.app.search.script_evidence import (
    _CALL,
    _MAX_BODY,
    _MAX_UNITS,
    _production,
    parse_script,
)
from server.code.app.search.script_options import _FUNCTION_HEAD, _option_names, _parameters
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_typescript_nodes import _grammar_for
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_call_sites import _FUNCTIONS, ScriptCalls
from server.code.domain.units import CodeUnit, budget_units, estimate_unit_tokens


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


def _owner(hit: CodeUnit, query: str, keys: set[str]) -> str:
    signature = _FUNCTION_HEAD.match(hit.body)
    if (
        not signature
        or not (params := _parameters(signature[0]))
        or len(set(params)) != len(params)
    ):
        return ""
    name = bare_name(hit.symbol)
    if "(" in query:
        calls = list(_CALL.finditer(query))
        if len(calls) != 1 or query.count("(") != 1 or calls[0][2] != name:
            return ""
        args = re.fullmatch(r"\s*(?:([\w$]+)\s*,\s*)?(\{[^{}]*\})\s*", calls[0][3])
        if not args or keys != _option_names(args[2]):
            return ""
        index = int(bool(args[1]))
        return params[index] if index < len(params) else ""
    # In prose the argument position is unknown. Require a named options
    # parameter and either the operation or its worker in the same module.
    targets = re.findall(r"\b(\w+)\s+with\s*\{", query)
    if len(targets) != 1 or "options" not in params:
        return ""
    target = targets[0]
    stem = hit.path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if target == name or (target == stem and re.match(rf"^{re.escape(target)}[A-Z_$]", name)):
        return "options"
    return ""


def _condition(site: Any) -> Any:
    node = site.parent
    for _ in range(32):
        if not node or node.type in _FUNCTIONS:
            break
        if node.type == "if_statement":
            test = node.child_by_field_name("condition")
            if test and test.start_byte <= site.start_byte < test.end_byte:
                return test
        node = node.parent
    return None


def _write(node: Any) -> bool:
    # In a destructuring assignment the target can be several patterns
    # below the left side. A parenthesized delete also hides the member.
    for _ in range(32):
        parent = node.parent
        if parent.type in {
            "assignment_expression",
            "augmented_assignment_expression",
            "for_in_statement",
        }:
            return bool(parent.child_by_field_name("left") == node)
        if parent.type == "unary_expression":
            return bool(parent.children[0].type == "delete")
        if parent.type in {"member_expression", "subscript_expression"}:
            if parent.child_by_field_name("object") != node:
                return False
            node = parent
            continue
        if parent.type not in {
            "parenthesized_expression",
            "as_expression",
            "non_null_expression",
            "type_assertion",
            "satisfies_expression",
        } and not parent.type.endswith("_pattern"):
            return bool(parent.type == "update_expression")
        node = parent
    return True


def _option_branch(hit: CodeUnit, source: str, keys: set[str], owner: str) -> set[int]:
    """Require both reads to resolve to the same parameter across the split."""
    data = source.encode()
    tree = parse_script(hit.path, data)
    if not tree or tree.root_node.has_error:
        return set()
    calls = ScriptCalls(
        ParsedFile(path=hit.path, lang=_grammar_for(hit.path), tree=tree, source=data)
    )
    refs = calls._occurrences(owner.encode())
    if not refs or calls._written(refs[0]):
        return set()
    param = refs[0]
    if param.parent.type == "required_parameter":
        param = param.parent
    if param.parent.type != "formal_parameters":
        return set()
    boundary = len(hit.body.encode())
    seen: set[bytes] = set()
    for site in refs[1:]:
        # Look for writes before narrowing to dot reads. A bracket or
        # parenthesized assignment can change the value between the reads.
        if site.type == "identifier" and _write(site):
            return set()
        member = site.parent
        if (
            member.type != "member_expression"
            or member.child_by_field_name("object") != site
            or not (field := member.child_by_field_name("property"))
            or field.text.decode() not in keys
            or calls._binding(site) != param
        ):
            continue
        if member.end_byte <= boundary:
            seen.add(field.text)
        elif field.text in seen and (test := _condition(site)) and test.start_byte >= boundary:
            return _decision_lines(source, test.parent.start_point[0], test.text.decode(), owner)
    return set()


def _decision_lines(text: str, start: int, test: str, owner: str) -> set[int]:
    """Keep the branch to the end, plus reads and declarations it depends on."""
    names = set(re.findall(r"[\w$]+", test))
    return {
        i
        for i, line in enumerate(text.split("\n"))
        if i >= start
        or owner in line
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
    # The importing file can rename a helper outside this chunk. Only
    # an incidental benchmark can give up its body for an option check.
    mentioned = set(re.findall(r"[\w$]+", query + " " + whole.body))
    return tuple(
        i
        for i, u in enumerate(page)
        if u.body
        and (
            u.path == whole.path
            or not _BENCH_INTENT.intersection(u.path.split("/")[:-1])
            or u.granularity != "unit"
            or bare_name(unnumbered(u.symbol)) in mentioned
            or any(key in u.body for key in keys)
        )
    )


async def fit_continuation(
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
    decisions: set[int] = set()
    if keys and _production(hit) and (owner := _owner(hit, query, keys)):
        decisions = await asyncio.to_thread(_option_branch, hit, whole.body, keys, owner)
        if st.result.budget is not None and not st.result.budget.left_ms():
            return None
    if not decisions and not re.search(
        rf"(?<![\w$.:\>]){re.escape(bare_name(hit.symbol))}\s*\(", query
    ):
        return None
    trade = decisions and not _BENCH_INTENT.intersection(re.findall(r"\w+", query.lower()))
    keep = _keep(page, whole, query, keys) if trade else tuple(range(len(page)))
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

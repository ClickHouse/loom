"""Show a Go method's option checks when its private implementation filled the page."""

from __future__ import annotations

import re
from itertools import chain

from server.code.app.search.go_callbacks import (
    _body,
    _field,
    _Function,
    _parse,
    _text,
    callback_lookup,
)
from server.code.app.search.go_evidence import _QUOTED, go_source
from server.code.app.search.go_result_fields import fit_result_fields
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.related_methods import _eligible
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.units import CodeUnit, whole_for_card

_TAG = re.compile(r'\b\w+:"[^",\s]*,([^"\s]+)"')
_SCALAR = re.compile(r"(?<![\w\]])(?:u?int(?:8|16|32|64)?|float(?:32|64)|bool|string|byte|rune)\b")


def _called_in_order(entry: _Function, private: str, check: str) -> bool:
    receiver = entry.receiver
    if not receiver:
        return False
    calls = []
    for node in named_descendants(_field(entry.node, "body")):
        if node.type in {"func_literal", "go_statement", "defer_statement"}:
            return False
        # A new local with the same name can change which method is called.
        if (
            node.type == "identifier"
            and _text(node) == receiver
            and (
                node.parent.type != "selector_expression" or _field(node.parent, "operand") != node
            )
        ):
            return False
        if node.type == "call_expression":
            name = entry.method(node, {receiver}, with_args=True)
            if name in (private, check):
                calls.append((name, node.start_byte))
    if [name for name, _ in calls] != [private, check]:
        return False
    # The option must run in a later statement. Arguments run before
    # their caller and two arms of one branch can never run together.
    steps = _body(entry.node)
    positions = [
        i
        for _, at in calls
        for i, step in enumerate(steps)
        if step.start_byte <= at < step.end_byte
    ]
    if len(positions) != 2:
        return False
    first, last = positions
    if first >= last or steps[first].type not in {"expression_statement", "for_statement"}:
        return False
    if any(
        n.type in {"return_statement", "goto_statement"} for n in named_descendants(steps[first])
    ):
        return False
    if not all(step.type == "expression_statement" for step in steps[first + 1 : last + 1]):
        return False
    return not any(
        n.type == "binary_expression" and _text(n, "operator") in {"&&", "||"}
        for n in named_descendants(steps[last])
    )


def _setup(
    head: CodeUnit, caller: CodeUnit, handler: CodeUnit, option: str, deadline: Budget | None
) -> tuple[int, ...]:
    entry = _parse(caller, 0, deadline)
    if not entry or not _called_in_order(entry, bare_name(head.symbol), bare_name(handler.symbol)):
        return ()
    method = _parse(handler, 0, deadline)
    if not method or not any(
        n.type == "selector_expression" and option in code_tokens(_text(n, "field"))
        for branch in named_descendants(method.node)
        if branch.type == "if_statement" and (test := _field(branch, "condition"))
        for n in chain((test,), named_descendants(test))
    ):
        return ()
    # Keep complete setup statements before a large branch. Do not hide a
    # second check for the option or part of the last included statement.
    impl = _parse(head, 0, deadline)
    if not impl:
        return ()
    steps = _body(impl.node)
    for i, step in enumerate(steps):
        if not i or step.type != "if_statement":
            continue
        if step.end_point[0] - step.start_point[0] < (head.end_line - head.start_line) // 2:
            continue
        if any(_text(s) not in {"return", "return nil"} for s in steps[i + 1 :]):
            return ()
        end = steps[i - 1].end_point[0]
        omitted = code_tokens(impl.source[step.start_byte :].decode())
        if step.start_point[0] <= end or {option, option + "s"}.intersection(omitted):
            return ()
        return (head.start_line + end,)
    return ()


def _methods(page: list[CodeUnit], query: str) -> tuple[int, int, str] | None:
    # An explicitly requested collection can depend on the long branch.
    if not _SCALAR.search(query) or re.search(r"\[\d*\]|\b(?:map\[|slices?\b|arrays?\b)", query):
        return None
    options = {
        item.partition(":")[0].lower() for group in _TAG.findall(query) for item in group.split(",")
    }
    if len(options) != 1:
        return None
    option = options.pop()
    head = page[0]
    owner, _, name = head.symbol.rpartition("::")
    if (
        len(option) < 3
        or not option.isidentifier()
        or "::" not in owner
        or not name.isidentifier()
        or not name[0].islower()
    ):
        return None
    public = name[0].upper() + name[1:]
    prose = _QUOTED.sub(" ", query)
    if not re.search(rf"\.{public}\s*\(", prose) or re.search(rf"\b{name}\s*\(", prose):
        return None
    callers = [i for i, u in enumerate(page) if u.symbol == f"{owner}::{public}"]
    matches = [
        i
        for i, u in enumerate(page)
        if i
        and u.symbol.rpartition("::")[0] == owner
        and u.elided
        and {option, option + "s"}.intersection(code_tokens(bare_name(u.symbol)))
    ]
    if len(callers) != 1 or len(matches) != 1 or callers[0] == matches[0]:
        return None
    return callers[0], matches[0], option


async def fit_method_options(
    st: _SearchState, ranked: list[CodeUnit], question: str, budget: int
) -> tuple[list[CodeUnit], int] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = st.result.units
    if not 3 <= len(page) <= _FIRST_PAGE or not page[0].body or not go_source(page[0].path):
        return None
    query = " ".join(question.split())
    if (
        len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or not (pair := _methods(page, query))
        or is_test_unit_path(page[0].path)
        or not _eligible(st, ranked, query, fixed=len(page))
        or not asks_for_behavior_source(query)
    ):
        return None
    caller, helper, option = pair
    chosen = (0, caller, helper)
    members = [page[i] for i in chosen]
    symbols = {u.symbol for u in members}
    if (
        any(u.path != page[0].path or u.kind != "function" or not u.unit_id for u in members)
        or len({u.unit_id for u in members}) != 3
        or any(len(st.ranked_symbols.get(u.unit_id, [])) > 1 for u in members)
        or any(
            a.start_line <= b.end_line and b.start_line <= a.end_line
            for i, a in enumerate(members)
            for b in members[:i]
        )
        or sum(unnumbered(u.symbol) in symbols for u in chain(ranked, st.repeated_units)) != 3
        or not group_subject(query, page, tuple(u.unit_id for u in members))
    ):
        return None
    trial = page.copy()
    for i in (caller, helper):
        if page[i].elided:
            if not (source := whole_for_card(page[i], ranked[i])):
                return None
            trial[i] = source
    deadline = st.result.budget
    span = await callback_lookup(
        lambda: _setup(trial[0], trial[caller], trial[helper], option, deadline), deadline
    )
    if not span:
        return None
    head = page[0]
    windows = {head.unit_id: (head.start_line, span[0])}
    result = fit_result_fields(trial, windows, chosen, budget)
    if result and result[0][1:] == trial[1:]:
        return result
    return None

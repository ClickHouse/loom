"""Show a Go method's option checks when its private implementation filled the page."""

from __future__ import annotations

import re
from itertools import chain
from typing import Any

from server.code.app.search.go_callbacks import (
    _binding,
    _body,
    _field,
    _Function,
    _one,
    _parse,
    _parts,
    _text,
    callback_lookup,
)
from server.code.app.search.go_evidence import _QUOTED, go_source
from server.code.app.search.go_registrations import _writes
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.ranked_python import source_lines
from server.code.app.search.related_methods import _eligible
from server.code.app.search.state import _FIRST_PAGE, DeferredSource, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.units import CodeUnit, estimate_unit_tokens, whole_for_card

_TAG = re.compile(r'\b\w+:"[^",\s]*,([^"\s]+)"')
_SCALAR = re.compile(
    r"(?<!\S)\*?(?:u?int(?:8|16|32|64)?|float(?:32|64)|bool|string|byte|rune)"
    r"\s+(?:(?:tagged|with (?:the )?tag)\s+)?`?$"
)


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


def _slice_test(test: Any) -> str:
    """Only skip the positive branch of a required slice comparison."""
    pending = [test]
    while pending:
        expr = pending.pop()
        if expr.type != "binary_expression":
            continue
        op = _text(expr, "operator")
        if op == "&&":
            pending.extend((_field(expr, "left"), _field(expr, "right")))
        elif op == "==" and _text(expr, "right") == "reflect.Slice":
            left = _text(expr, "left")
            if re.fullmatch(r"\w+(?:\.\w+)*\.Kind\(\)", left):
                return left
    return ""


def _allocated_slice(expr: Any, field: str) -> bool:
    if not expr or expr.type != "call_expression":
        return False
    args = _parts(_field(expr, "arguments"))
    if args and _text(expr, "function") == "reflect.Append":
        expr = args[0]
        args = _parts(_field(expr, "arguments"))
    return bool(args and _text(expr, "function") == "reflect.MakeSlice" and _text(args[0]) == field)


def _initializes_element(call: Any) -> bool:
    # A local value can point into the input row. Only an immediately
    # preceding allocation proves that this write fills a new element.
    statement = call.parent
    if not statement or statement.type != "expression_statement":
        return False
    name, expr = _binding(statement.prev_named_sibling)
    return bool(
        name
        and _text(expr, "function") == "reflect.New"
        and _text(call, "function") == f"{name}.Elem().Set"
    )


def _slice_destination(method: _Function, branch: Any, field: str, owners: set[str]) -> str:
    """Tie the slice type to the value it describes, before the loop can change it."""
    owner = field.rpartition(".")[0]
    if (owner and owner not in owners) or _field(branch, "initializer"):
        return ""
    destination = ""
    dereferenced: dict[str, Any] = {}
    for step, left in _writes(method.node):
        if step.start_byte >= branch.start_byte:
            break
        if destination:
            name = _text(left)
            if name not in {field, destination, owner}:
                continue
            # A pointer check can unwrap the type and value together.
            if owner or name in dereferenced or _text(_one(step, "right")) != f"{name}.Elem()":
                return ""
            dereferenced[name] = step.parent
            continue
        name, expr = _binding(step)
        if not name or step.parent.end_byte < branch.end_byte:
            continue
        function = _field(expr, "function")
        if owner:
            if (
                _text(function, "field") == "FieldByName"
                and _text(_one(expr, "arguments"), "operand") == owner
            ):
                destination = name
        elif name == field and _text(function, "field") == "Type" and not _parts(expr, "arguments"):
            destination = _text(function, "operand")
    if dereferenced and dereferenced.get(field) != dereferenced.get(destination):
        return ""
    # A local can be a different field of the row, even if it receives
    # the slice just built. Require a parameter or the checked field.
    if not owner and destination not in {
        _text(param, "name") for param in _parts(method.node, "parameters")
    }:
        return ""
    return destination if destination.isidentifier() else ""


def _scope_end(step: Any) -> int:
    # A grouped var declaration has a separate specification list.
    scope = step.parent
    while scope.type in {"var_spec_list", "var_declaration", "const_declaration"}:
        scope = scope.parent
    return int(scope.end_byte)


def _slice_assignments(block: Any, field: str, value: str) -> bool:
    """A declaration in a nested block cannot authorize a later write outside it."""
    local_end: dict[str, int] = {}
    for step, left in _writes(block):
        name = _text(left)
        if name == field.partition(".")[0]:
            return False
        if step.type == "range_clause":
            if any(child.type == "=" for child in step.children):
                return False
        elif step.type == "assignment_statement":
            if local_end.get(name, 0) < step.end_byte:
                return False
            if name == value:
                expr = _one(step, "right")
                args = _parts(expr, "arguments")
                if (
                    _text(expr, "function") != "reflect.Append"
                    or not args
                    or _text(args[0]) != value
                ):
                    return False
        else:
            local_end[name] = _scope_end(step)
    return True


def _base_name(expr: Any) -> str:
    # Follow the grammar's operand through projections, including type
    # assertions. They can narrow a pointer without copying its target.
    while expr:
        if expr.type == "parenthesized_expression":
            expr = _one(expr)
        elif expr.type == "call_expression":
            expr = _field(_field(expr, "function"), "operand")
        elif operand := _field(expr, "operand"):
            expr = operand
        else:
            break
    return _text(expr)


def _bound_calls(method: _Function, block: Any) -> set[str]:
    """A method value retains its receiver even when invoked by a local name."""
    # The file need not declare a parameter's named function type.
    bound = {
        _text(n)
        for param in _parts(method.node, "parameters")
        for n in param.children_by_field_name("name")
    }
    for step, left in _writes(method.node):
        if step.start_byte >= block.end_byte:
            break
        for value in _parts(step, "value" if step.type == "var_spec" else "right"):
            while value and value.type == "parenthesized_expression":
                value = _one(value)
            if value and (
                value.type in {"selector_expression", "func_literal"} or _text(value) in bound
            ):
                bound.add(_text(left))
    return bound


def _keep_invocation(node: Any, block: Any, kept: set[int]) -> bool:
    """Keep the complete binding of the result and any same-line condition."""
    step = node.parent.parent
    if not step or _binding(step)[1] != node:
        return False
    if step.parent.type == "if_statement":
        condition = _field(step.parent, "condition")
        if (
            not condition
            or condition.end_point[0] != step.end_point[0]
            or any(
                n.type == "return_statement"
                for n in named_descendants(_field(step.parent, "consequence"))
            )
        ):
            return False
    elif step.parent.parent != block:
        return False
    kept.update(range(step.start_point[0], step.end_point[0] + 1))
    return True


def _passes_outer_value(
    method: _Function, block: Any, field: str, destination: str, kept: set[int]
) -> bool:
    """A call inside an initializer can mutate a parameter or a bound pointer."""
    names = {
        _text(n)
        for param in _parts(method.node, "parameters")
        for n in param.children_by_field_name("name")
    }
    steps = _body(method.node)
    result = _text(_field(method.node, "result"))
    returned = _text(_one(steps[-1])) if steps and steps[-1].type == "return_statement" else ""
    collector = ""
    for step, left in _writes(method.node):
        if step.start_byte >= block.start_byte:
            break
        if _scope_end(step) >= block.end_byte:
            names.add(_text(left))
            name, expr = _binding(step)
            if returned and _text(left) == returned:
                # A separately allocated result can collect a conversion
                # error without changing the target or its other fields.
                collector = name if name == returned and _text(expr) == result + "{}" else ""
    # The caller already checks all uses of the destination. The field
    # describes the tested type used to allocate the collection.
    names.difference_update((destination, field.partition(".")[0]))
    if method.receiver:
        names.add(method.receiver)
    # Ranging over strings supplies values. Elements of another collection
    # can alias the record even when the collection itself is local.
    strings = {
        _text(n)
        for param in _parts(method.node, "parameters")
        if _text(param, "type") == "[]string"
        for n in param.children_by_field_name("name")
    }
    for step, left in _writes(block):
        if step.type == "range_clause":
            if _text(step, "right") not in strings:
                names.add(_text(left))
            continue
        right = _parts(step, "value" if step.type == "var_spec" else "right")
        if len(right) == 1 and _text(right[0], "function") == "strings.Split":
            strings.add(_text(left))
        else:
            strings.discard(_text(left))
        if any(_base_name(value) in names for value in right):
            names.add(_text(left))
    bound = _bound_calls(method, block)
    lookups = set()
    for node in named_descendants(block):
        if node.type != "call_expression":
            continue
        function = _field(node, "function")
        while function and function.type == "parenthesized_expression":
            function = _one(function)
        if _text(function) in bound:
            return True
        if _text(function) in names:
            # Preserve both the lookup and the invocation. An indexed
            # function or range value has no visible lookup to explain it.
            if _text(function) not in lookups or not _keep_invocation(node, block, kept):
                return True
        receiver = _field(function, "operand")
        if _base_name(receiver) in names:
            arg = _one(node, "arguments")
            if (
                _text(receiver) != collector
                or node.parent.type != "expression_statement"
                or not arg
                or arg.type != "composite_literal"
                or _text(arg, "type") != result
            ):
                # Keep a direct lookup in full. A nested call also needs
                # its controlling statement, so keep the original body.
                step = node.parent.parent
                if not step or _binding(step)[1] != node or step.parent.parent != block:
                    return True
                lookups.add(_binding(step)[0])
                kept.update(range(step.start_point[0], step.end_point[0] + 1))
        if any(
            n.type == "identifier" and _text(n) in names
            for n in named_descendants(_field(node, "arguments"))
        ):
            return True
    return False


def _slice_writes(block: Any, steps: list[Any], field: str, destination: str) -> set[int]:
    """Keep the tested slice's allocation and final write, or decline the gap."""
    last = steps[-1]
    call = _one(last)
    if (
        last.type != "expression_statement"
        or not call
        or call.type != "call_expression"
        or _text(call, "function") != f"{destination}.Set"
    ):
        return set()
    value = _text(_one(call, "arguments"))
    allocation = [
        step
        for step in steps[:-1]
        if (binding := _binding(step))[0] == value and _allocated_slice(binding[1], field)
    ]
    if not value or len(allocation) != 1 or not _slice_assignments(block, field, value):
        return set()
    receiver = _field(_field(call, "function"), "operand")
    for node in named_descendants(block):
        if node.type == "identifier" and _text(node) == destination and node != receiver:
            return set()
        # A temporary container can retain any of its elements, including
        # a pointer to the row. Only inline arguments (checked separately)
        # and direct returns leave no local container to follow.
        if node.type == "composite_literal" and node.parent.type != "argument_list":
            if (
                node.parent.type != "expression_list"
                or node.parent.parent.type != "return_statement"
            ):
                return set()
        # An indexed callback such as functions[i](raw) can parse as a
        # generic conversion. Only a slice conversion is unambiguous here.
        if node.type == "type_conversion_expression" and _text(node, "type") not in {
            "[]byte",
            "[]rune",
        }:
            return set()
        if node.type == "unary_expression" and _text(node, "operator") in {"&", "<-"}:
            return set()
        # Type switches and channel operations can introduce aliases
        # without an ordinary assignment. Accept only understood control flow.
        if node.type == "func_literal" or (
            node.type.endswith("_statement")
            and node.type
            not in {
                "if_statement",
                "for_statement",
                "assignment_statement",
                "expression_statement",
                "return_statement",
                "break_statement",
                "continue_statement",
            }
        ):
            return set()
        if node.type == "call_expression" and node != call:
            function = _field(node, "function")
            if _initializes_element(node):
                continue
            if _text(function, "field").startswith("Set"):
                return set()
            if node.parent.type == "expression_statement":
                # A conversion error can be collected as a literal.
                arg = _one(node, "arguments")
                if not arg or arg.type != "composite_literal":
                    return set()
    return {
        i for step in (*allocation, last) for i in range(step.start_point[0], step.end_point[0] + 1)
    }


def _slice_gap(
    unit: CodeUnit, method: _Function, branch: Any, kind: str, owners: set[str] | None = None
) -> list[int]:
    """Keep a loop over input values when it might set a scalar destination."""
    block = _field(branch, "consequence")
    field = kind.removesuffix(".Kind()")
    steps = _body(branch, "consequence")
    if not field or not steps:
        return []
    start, end = block.start_point[0] + 1, block.end_point[0]
    destination = _slice_destination(method, branch, field, owners or set())
    if (
        not destination
        or not (kept := _slice_writes(block, steps, field, destination))
        or _passes_outer_value(method, block, field, destination, kept)
    ):
        return []
    return [unit.start_line + i for i in range(start, end) if i not in kept]


def _comments(unit: CodeUnit, method: _Function) -> list[int]:
    # Match complete comment lines, never text inside multiline strings.
    lines = method.source.split(b"\n")
    return [
        unit.start_line + n.start_point[0]
        for n in named_descendants(method.node)
        if n.type == "comment"
        and n.text.startswith(b"//")
        and not lines[n.start_point[0]][: n.start_point[1]].strip()
    ]


def _handler_omissions(method: _Function, handler: CodeUnit, option: str) -> list[int] | None:
    observed = False
    for branch in named_descendants(method.node, stop_at="func_literal"):
        if branch.type != "if_statement":
            continue
        test = _field(branch, "condition")
        owners = {
            _text(n, "operand")
            for n in chain((test,), named_descendants(test, stop_at="func_literal"))
            if n.type == "selector_expression" and option in code_tokens(_text(n, "field"))
        }
        if not owners:
            continue
        observed = True
        # The struct case can set a scalar field of the enclosing object.
        for step in _body(branch, "consequence"):
            other = _field(step, "alternative")
            if step.type != "if_statement" or not other or other.type != "if_statement":
                continue
            kind = _slice_test(_field(other, "condition"))
            if kind and _text(step, "condition") == f"{kind} == reflect.Struct":
                return _slice_gap(handler, method, other, kind, owners)
    return [] if observed else None


def _omissions(
    head: CodeUnit, caller: CodeUnit, handler: CodeUnit, option: str, deadline: Budget | None
) -> tuple[int, ...]:
    entry = _parse(caller, 0, deadline)
    if not entry or not _called_in_order(entry, bare_name(head.symbol), bare_name(handler.symbol)):
        return ()
    method = _parse(handler, 0, deadline)
    if not method or (extra := _handler_omissions(method, handler, option)) is None:
        return ()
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
        kind = _slice_test(_field(step, "condition"))
        if not kind or not (gap := _slice_gap(head, impl, step, kind)):
            return ()
        omitted = code_tokens(_text(step, "consequence"))
        if {option, option + "s"}.intersection(omitted):
            return ()
        if extra:
            extra.extend(_comments(handler, method))
        return (*gap, *_comments(head, impl), *extra)
    return ()


def _preview(unit: CodeUnit, skip: set[int]) -> CodeUnit:
    lines = source_lines(unit)
    body = "".join(f"{n}\t{line}" for n, line in enumerate(lines, unit.start_line) if n not in skip)
    return unit.model_copy(
        update={
            "granularity": "preview",
            "signature": "",
            "description": "",
            "body": body,
            "next": f"code.symbol name={unit.symbol}",
        }
    )


def _fit(
    trial: list[CodeUnit],
    caller: int,
    helper: int,
    omitted: tuple[int, ...],
    budget: int,
    *,
    caller_was_elided: bool,
) -> tuple[list[CodeUnit], int] | None:
    skip = set(omitted)
    trial[0] = _preview(trial[0], skip)
    cost = sum(map(estimate_unit_tokens, trial))
    if caller_was_elided and cost > budget:
        unit = trial[caller]
        body = "".join(source_lines(unit))
        if body and len(body) < len(unit.body):
            trial[caller] = unit.model_copy(
                update={
                    "body": body,
                    "signature": "",
                    "description": "",
                    "granularity": "window",
                }
            )
            cost = sum(map(estimate_unit_tokens, trial))
    handler = trial[helper]
    if cost > budget and any(handler.start_line <= n <= handler.end_line for n in skip):
        trial[helper] = _preview(handler, skip)
        cost = sum(map(estimate_unit_tokens, trial))
    return (trial, cost) if trial[0].body and trial[helper].body else None


def _methods(page: list[CodeUnit], query: str) -> tuple[int, int, str] | None:
    # An explicitly requested collection can depend on the long branch.
    if re.search(r"\[\d*\]|\b(?:map\[|slices?\b|arrays?\b)", query, re.I):
        return None
    options: set[str] = set()
    for tag in _TAG.finditer(query):
        if not _SCALAR.search(query, max(0, tag.start() - 48), tag.start()):
            return None
        options.update(item.partition(":")[0].lower() for item in tag[1].split(","))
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
    st: _SearchState, ranked: list[CodeUnit], question: str, budget: int, *, defer: bool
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
    omitted = await callback_lookup(
        lambda: _omissions(trial[0], trial[caller], trial[helper], option, deadline), deadline
    )
    if not omitted:
        return None
    selection = _fit(trial, caller, helper, omitted, budget, caller_was_elided=page[caller].elided)
    if not selection or selection[1] <= budget:
        return selection
    if defer:
        st.result.deferred_source = DeferredSource(
            tuple((page[i], trial[i]) for i in chosen if trial[i] is not page[i]),
            selection[1] - st.result.tokens_returned,
        )
    return None

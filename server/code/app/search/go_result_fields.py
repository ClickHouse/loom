"""Show where a Go package function fills the fields the caller observes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, NamedTuple

from server.code.app.search.go_arguments import _matches, _params
from server.code.app.search.go_callbacks import (
    _binding,
    _body,
    _field,
    _Function,
    _one,
    _parse,
    _parts,
    _returned,
    _text,
    callback_lookup,
)
from server.code.app.search.go_evidence import (
    _INERT,
    _QUOTED,
    _clean,
    _declaration,
    _lines,
    package_selector,
)
from server.code.app.search.go_method_path import _field as field_type
from server.code.app.search.go_method_path import _members, receiver_body
from server.code.app.search.state import _POOL_KEEP
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units


def _observed(
    query: str, producer: CodeUnit, method: CodeUnit, reader: CodeUnit, helper: CodeUnit
) -> tuple[str, str] | None:
    """One method reuses the package function, then both paths index the same field."""
    text = _QUOTED.sub("_", query).replace("`", "")
    read = bare_name(reader.symbol)
    objects = re.findall(rf"(?<![\w.])(\w+)\.{read}\(", text)
    if len(objects) != 1:
        return None
    obj = objects[0]
    # Require a standalone observation in prose, never an operand in a code fragment.
    fields = re.findall(
        rf"(?i:\b(?:what|which)\s+(?:\w+\s+)*(?:in|of|is))\s+{obj}\.([A-Z]\w*)(?=\s*(?:\?|(?i:and)\b))",
        text,
    )
    if (
        len(fields) != 1
        # The binding and the two reads must account for every use of the result.
        or len(re.findall(rf"\b{obj}\b", text)) != 3
        or not re.search(rf"(?<![\w.]){obj}\s*:=\s*\w+\.{bare_name(method.symbol)}\(", text)
        or not (decl := _declaration(method))
        or not (outer := receiver_body(decl))
        or not (inner := _declaration(helper))
        or not (delegate := receiver_body(inner))
    ):
        return None
    name = bare_name(producer.symbol)
    field = fields[0]
    call = re.fullmatch(
        rf"(\w+) := {name}\({outer[0]}\.{field}(?:, \w+)*\) (.*) return \1 }}", outer[1]
    )
    if (
        not call
        or re.search(rf"\b{name}\b(?!\()", decl[1].partition("{")[0])
        or re.search(rf"\b{call[1]}\b(?!\.)|\b{call[1]}\.{field}\b", call[2])
        or not re.search(rf"(?<![\w.]){delegate[0]}\.{field}\b", delegate[1])
    ):
        return None
    left = set(re.findall(rf"(?<![\w.]){call[1]}\.(\w+)\[", call[2]))
    right = set(re.findall(rf"(?<![\w.]){delegate[0]}\.(\w+)\[", delegate[1]))
    shared = left & right
    if len(shared) != 1 or field in shared:
        return None
    indexed = next(iter(shared))
    return field, indexed


def _preserved(fn: _Function | None, indexed: str, *, adjusts: bool) -> bool:
    """The outer method can adjust individual offsets. Neither method can replace the list."""
    if not fn or not (steps := _body(fn.node)):
        return False
    obj = fn.receiver
    if adjusts:
        obj = _text(_returned(steps[-1]))
        if not obj or _binding(steps[0])[0] != obj:
            return False
    for use in named_descendants(_field(fn.node, "body")):
        if adjusts and (
            use.start_byte < steps[0].end_byte or use.start_byte >= steps[-1].start_byte
        ):
            continue
        if use.type in {"defer_statement", "go_statement", "func_literal"}:
            return False
        if use.type != "identifier" or _text(use) != obj:
            continue
        selector = use.parent
        if selector.type != "selector_expression":
            return False
        site = selector.parent
        if _text(selector, "field") == indexed:
            if site.type == "argument_list" and _text(site.parent, "function") in {"len", "cap"}:
                continue
            if site.type in {"range_clause", "binary_expression"}:
                continue
            if site.type != "index_expression":
                return False
            site = site.parent
        if adjusts and _text(site.parent, "operator") in {"+=", "-="}:
            continue
        if site.type in {
            "unary_expression",
            "parenthesized_expression",
            "call_expression",
        } or site == _field(site.parent, "left"):
            return False
    return True


def _plain_test(test: Any) -> bool:
    """Exclude callbacks, address escapes and calls that can mutate a guard's inputs."""
    return not any(
        n.type == "func_literal"
        or _text(n, "operator") == "&"
        or (n.type == "call_expression" and _text(n, "function") not in {"len", "cap"})
        for n in (test, *named_descendants(test))
    )


def _delegates(reader: CodeUnit, units: dict[str, CodeUnit], deadline: Budget | None) -> bool:
    """Only early returns can precede the verified delegation."""
    if not (fn := _parse(reader, 0, deadline)) or not (steps := _body(fn.node)):
        return False
    result = _returned(steps[-1])
    if not result or any(
        n.type == "unary_expression" and _text(n, "operator") == "&"
        for n in named_descendants(fn.node)
    ):
        return False
    prefix = steps[:-1] if result.type == "call_expression" else steps[:-2]
    if not all(
        step.type == "if_statement"
        and not _field(step, "initializer")
        and not _field(step, "alternative")
        and len(body := _body(step, "consequence")) == 1
        and body[0].type == "return_statement"
        for step in prefix
    ):
        return False
    # A false guard can still alter the receiver before delegation. Resolve at most
    # one zero-argument predicate and require a single read-only return.
    calls = [
        n
        for step in prefix
        for n in named_descendants(step)
        if n.type == "call_expression" and _text(n, "function") not in {"len", "cap"}
    ]
    if not calls:
        return True
    owner = reader.symbol.rpartition("::")[0]
    if (
        len(calls) != 1
        or not (name := fn.method(calls[0], {fn.receiver}))
        or not (unit := units.get(f"{owner}::{name}"))
        or not (check := _parse(unit, 0, deadline))
        or _parts(check.node, "parameters")
        or _text(check.node, "result") != "bool"
        or len(body := _body(check.node)) != 1
        or not (test := _returned(body[0]))
    ):
        return False
    return _plain_test(test)


def _accumulates(block: Any, loop: Any, outputs: dict[str, str]) -> bool:
    """Only a self-append may write either list between the loop and the field stores."""
    names = set(outputs.values())
    appended = set()
    for use in named_descendants(block):
        if use.start_byte < loop.start_byte:
            continue
        if use.type == "func_literal":
            return False
        if use.type != "identifier" or (name := _text(use)) not in names:
            continue
        parent = use.parent
        if parent.type == "argument_list":
            if _text(parent.parent, "function") in {"len", "cap"}:
                continue
            parent = parent.parent.parent
        # A declaration, a grouped assignment or an address escape breaks the link.
        if parent.type != "expression_list":
            return False
        step = parent.parent
        target, value = _binding(step, "assignment_statement")
        if parent == _field(step, "right") and outputs.get(target) == name:
            continue
        if (
            target != name
            or _text(step, "operator") != "="
            or _text(value, "function") != "append"
            or not (args := _parts(value, "arguments"))
            or _text(args[0]) != name
        ):
            return False
        if step.start_byte < loop.end_byte:
            appended.add(name)
    return appended == names


def _collects(branch: Any, result: str, fields: set[str]) -> bool:
    """Both fields take their values from different lists built in the same loop."""
    targets = {f"{result}.{field}" for field in fields}
    outputs: dict[str, str] = {}
    steps = _body(branch, "consequence")
    # The window ends at the guard. A fallthrough can replace both fields afterward.
    if not steps or steps[-1].type != "return_statement":
        return False
    for step in reversed(steps):
        if step.type == "for_statement":
            names = set(outputs.values())
            return (
                outputs.keys() == targets
                and len(names) == len(targets)
                and _accumulates(_field(branch, "consequence"), step, outputs)
            )
        name, value = _binding(step, "assignment_statement")
        if step.type == "assignment_statement" and (not name or name == result):
            return False
        if name in targets:
            if name in outputs or _text(step, "operator") != "=":
                return False
            if value and value.type == "call_expression":
                value = _one(value, "arguments")
            if not value or value.type != "identifier":
                return False
            outputs[name] = _text(value)
    return False


def _diverts(step: Any, params: set[str], scan: tuple[str, str] | None) -> bool:
    """An omitted statement must not exit early or redirect an input."""
    for use in (step, *named_descendants(step, stop_at="func_literal")):
        if (
            use.type in {"return_statement", "goto_statement", "continue_statement"}
            or _text(use, "function") == "panic"
        ):
            return True
        if use.type == "break_statement":
            # Past the end of this scan there is no input left to dispatch.
            if (
                not scan
                or _text(step, "condition") != f"{scan[1]} > len({scan[0]})"
                or _field(step, "initializer")
                or _body(step, "consequence") != [use]
                or _text(use) != "break"
            ):
                return True
        if use.type == "identifier" and _text(use) in params:
            site = use.parent
            if (
                site.type == "parenthesized_expression"
                or site == _field(site.parent, "left")
                or _text(site, "operator") == "&"
            ):
                return True
    return False


def _scan_index(switch: Any, obj: str) -> tuple[str, str] | None:
    """A scanner dispatches on an input element or a literal sentinel."""
    key = _text(switch, "value")
    sources = set()
    for use in named_descendants(switch.parent):
        if use == switch:
            break
        if use.type != "identifier" or _text(use) != key:
            continue
        if use.parent.type == "var_spec" and not _field(use.parent, "value"):
            continue
        step = use.parent.parent
        if _text(step, "left") != key or not (value := _one(step, "right")):
            return None
        if value.type in {"rune_literal", "int_literal", "interpreted_string_literal"}:
            continue
        source, index = _text(value, "operand"), _text(value, "index")
        if (
            value.type != "index_expression"
            or not re.fullmatch(rf"{obj}\.\w+", source)
            or not index.isidentifier()
        ):
            return None
        sources.add((source, index))
    return next(iter(sources)) if len(sources) == 1 else None


def _guard(branch: Any, obj: str, params: set[str]) -> Any:
    """Keep enclosing conditions and reject earlier exits on the path to the loop."""
    window = branch
    scan = None
    while branch.type != "function_declaration":
        parent = branch.parent
        if parent.type in {"if_statement", "expression_case", "default_case"}:
            window = parent
        elif parent.type == "expression_switch_statement":
            key = _field(parent, "value")
            if _field(parent, "initializer") or (key and key.type != "identifier"):
                return None
            if not key:
                if window.type != "default_case" or _parts(parent) != [window]:
                    return None
                window = parent
            elif len(_parts(parent)) == 2:
                scan = scan or _scan_index(parent, obj)
                window = parent
            elif scan or not (scan := _scan_index(parent, obj)):
                return None
        elif parent.type == "for_statement":
            # Only the bounds and advancement of the same input scan may be omitted.
            if not scan:
                return None
            source, index = scan
            bound = rf"{index}\s*<=?\s*len\({re.escape(source)}\)(?:\s*\+\s*\d+)?"
            if not re.fullmatch(
                rf"for\s+(?:{bound}|;\s*;\s*{index}\+\+)\s*", _text(parent).partition("{")[0]
            ):
                return None
        elif parent.type == "statement_list":
            for step in _parts(parent):
                if step == branch:
                    break
                # The caller passed the address of a freshly allocated context.
                if (
                    step.type == "if_statement"
                    and _text(step, "condition") in {f"{obj} == nil", f"nil == {obj}"}
                    and not (_field(step, "initializer") or _field(step, "alternative"))
                ):
                    continue
                if _diverts(step, params, scan):
                    return None
        elif parent.type not in {"block", "function_declaration"}:
            return None
        branch = parent
    return window


def _field_use(selector: Any) -> bool:
    """A field may be assigned or inspected directly. Never follow an alias."""
    site = selector.parent
    if site.type == "expression_list":
        return bool(site == _field(site.parent, "left"))
    if site.type == "binary_expression":
        return True
    if site.type == "argument_list":
        return _text(site.parent, "function") in {"len", "cap"}
    # A conversion followed by an immediate dereference copies the value.
    if site.type == "parenthesized_expression":
        site = site.parent
    if _text(site, "operator") != "&":
        return False
    cast = site.parent.parent
    pointer = cast.parent.parent
    copy = pointer.parent
    return (
        _text(cast, "function") == "unsafe.Pointer"
        and bool(re.fullmatch(r"\(\*\w+\)", _text(pointer, "function")))
        and _text(copy, "operator") == "*"
        and _binding(copy.parent.parent)[1] == copy
    )


def _package_calls(node: Any, calls: dict[str, int]) -> dict[str, int]:
    """A parameter or local binding can redirect a call to a different function."""
    visible = calls.copy()
    declaration = _field(node, "name")
    for use in named_descendants(node, stop_at="func_literal"):
        if (
            use.type == "identifier"
            and use != declaration
            and use != _field(use.parent, "function")
        ):
            visible.pop(_text(use), None)
    return visible


def _data_fields(shape: CodeUnit, member: str) -> set[str]:
    """Only direct data fields can be distinguished from bound methods by name."""
    scalar = r"bool|byte|rune|string|u?int(?:8|16|32|64)?|uintptr|float(?:32|64)|complex(?:64|128)"
    field = re.compile(rf"(\w+)\s+(?:\[\])?(?:{scalar})")
    return {member} | {
        m[1] for line in _clean(_lines(shape)).splitlines() if (m := field.fullmatch(line.strip()))
    }


def _forwarding(node: Any, sites: dict[str, Any], *, writes: bool) -> bool:
    if not writes:
        return _separate_writers(node, set(sites))
    # A recursive scanner takes the next position from its callees. A bare call
    # followed by a direct assignment could silently replace a collected field.
    return _text(node, "name") in sites and all(
        call.parent.parent.type == "assignment_statement"
        and _one(call.parent.parent, "right") == call
        for call in sites.values()
    )


class _Effect(NamedTuple):
    span: tuple[int, int] | None
    writes: set[str]
    forwards: bool


def _branch(
    node: Any, calls: dict[str, int], typ: str, member: str, fields: set[str], data: set[str]
) -> _Effect | None:
    """An unverified helper cannot establish that another helper is the only writer."""
    params = _params(node)
    position = calls[_text(node, "name")]
    if position >= len(params) or params[position][1] != "*" + typ:
        return None
    obj = params[position][0]
    if obj == "_":
        return _Effect(None, set(), False)
    targets = _package_calls(node, calls)
    forwarded: dict[str, Any] = {}
    body = list(named_descendants(_field(node, "body"), stop_at="func_literal"))
    matches = [
        n for n in body if n.type == "if_statement" and _collects(n, f"{obj}.{member}", fields)
    ]
    window = None
    if matches and (
        len(matches) != 1 or not (window := _guard(matches[0], obj, {name for name, _ in params}))
    ):
        return None
    closures = set()
    outside = set()
    for use in body:
        if use.type in {"defer_statement", "go_statement", "fallthrough_statement"}:
            return None
        if use.type == "func_literal":
            name, value = _binding(use.parent.parent)
            if (
                not name
                or value != use
                or not window
                or window.type not in {"expression_case", "default_case"}
            ):
                return None
            closures.add(name)
        if use.type != "identifier":
            continue
        parent = use.parent
        visible = window and window.start_byte <= use.start_byte < window.end_byte
        # Local closures may only be called directly in other arms of the switch.
        if _text(use) in closures and (
            not window
            or visible
            or use != _field(parent, "function")
            or not window.parent.start_byte <= use.start_byte < window.parent.end_byte
        ):
            return None
        if _text(use) != obj:
            continue
        if parent.type == "binary_expression" and "nil" in {
            _text(parent, "left"),
            _text(parent, "right"),
        }:
            continue
        if parent.type == "argument_list":
            target = _text(parent.parent, "function")
            if visible or target in forwarded or targets.get(target) != _parts(parent).index(use):
                return None
            forwarded[target] = parent.parent
            continue
        if (
            parent.type != "selector_expression"
            or parent == _field(parent.parent, "function")
            or _text(parent, "field") not in data
        ):
            return None
        if _text(parent, "field") == member:
            # A visible fallback follows the selected branch's unconditional return.
            if visible and use.start_byte >= matches[0].end_byte:
                continue
            selector = parent.parent
            if not _field_use(selector):
                return None
            field = _text(selector, "field")
            if not visible and selector.parent.type == "expression_list" and field in fields:
                outside.add(field)
    if forwarded and not _forwarding(node, forwarded, writes=bool(window or outside)):
        return None
    if not window:
        return _Effect(None, outside, bool(forwarded))
    # A default arm depends on every other label, including the ones that follow it.
    if window.type == "default_case":
        window = window.parent
    end = window.end_point.row - int(window.end_point.column == 0)
    return _Effect((window.start_point.row, end), outside, bool(forwarded))


def _calls(node: Any, binding: Any, result: Any, method: str, data: set[str]) -> dict[str, int]:
    """Account for the context wherever it is passed, including inside another call."""
    local = _text(result, "operand")
    member = _text(result, "field")
    calls: dict[str, int] = {}
    for use in named_descendants(node):
        if use.start_byte < binding.end_byte:
            continue
        if use.type in {"go_statement", "defer_statement", "func_literal"}:
            return {}
        if use.type != "identifier" or _text(use) != local:
            continue
        parent = use.parent
        if parent.type == "selector_expression":
            if _text(parent, "field") not in data or _field(parent.parent, "function") == parent:
                return {}
            if _text(parent, "field") != member or parent == result:
                continue
            # Only the verified method can reuse the result on another branch.
            selector = parent.parent
            if _text(selector, "field") == method and selector == _field(
                selector.parent, "function"
            ):
                continue
            return {}
        if parent.type != "argument_list":
            return {}
        callee = _field(parent.parent, "function")
        name = _text(callee)
        if not callee or callee.type != "identifier" or not name[0].islower():
            return {}
        position = _parts(parent).index(use)
        if calls.setdefault(name, position) != position:
            return {}
    return calls


def _chunks(
    ranked: list[CodeUnit], duplicates: Sequence[CodeUnit], symbol: str, path: str
) -> tuple[CodeUnit, CodeUnit | None] | None:
    """A ranked continuation needs its own header in the deduplicated tail."""
    hits = [u for u in ranked if unnumbered(u.symbol) == symbol]
    if len(hits) != 1 or hits[0].path != path or hits[0].symbol != symbol:
        return None
    unit = hits[0]
    hidden = [u for u in duplicates if unnumbered(u.symbol) == symbol]
    if not hidden:
        return unit, None
    head = hidden[0]
    if (
        len(hidden) != 1
        or not head.unit_id
        or any(u.unit_id == head.unit_id for u in ranked)
        or head.path != path
        or head.symbol != symbol
        or head.kind != "function"
        or head.end_line + 1 != unit.start_line
        or not head.body.endswith("\n")
        or not (lines := _lines(head))
        or not unit.body.startswith(continuation_prefix("//") + lines[0].strip()[:160] + "\n")
    ):
        return None
    return unit, head


def _inputs(
    query: str, producer: CodeUnit, source: _Function, method: _Function
) -> tuple[str, tuple[str, ...]]:
    """The method must forward its single string argument to the same parameter."""
    params, arguments = _params(source.node), _params(method.node)
    passed = _parts(_one(_body(method.node)[0], "right"), "arguments")
    if (
        len(params) != 2
        or len(arguments) != 1
        or params[1][1] != "string"
        or arguments[0][1] != "string"
        or len(passed) != 2
        or _text(passed[1]) != arguments[0][0]
    ):
        return "", ()
    package = ".".join(package_selector(producer))
    literal = r'"([^"\\\s]+)"'
    first = re.search(rf"(?<![\w.])(\w+) := {re.escape(package)}\(\w+, {literal}\)", query)
    if not first or query.count(package + "(") != 1:
        return "", ()
    selector = f"{first[1]}.{_text(method.node, 'name')}"
    rest = query[first.end() :]
    second = re.search(rf"(?<![\w.])\w+ := {re.escape(selector)}\({literal}\)", rest)
    if not second or rest.count(selector + "(") != 1 or not (first[2] + second[1]).isascii():
        return "", ()
    return params[1][0], (first[2], second[1])


def _excluded(test: Any, item: str, values: tuple[str, ...], depth: int = 0) -> bool:
    """Only a known false condition can exclude a return for both calls."""
    if depth >= 8:
        return False
    if test.type == "parenthesized_expression":
        return _excluded(_one(test), item, values, depth + 1)
    op = _text(test, "operator")
    if op in {"&&", "||"}:
        combine = all if op == "||" else any
        return combine(
            _excluded(_field(test, side), item, values, depth + 1) for side in ("left", "right")
        )
    return all(_matches(_text(test), item, value) is False for value in values)


def _prefix(steps: list[Any], item: str, values: tuple[str, ...]) -> bool:
    """Do not start a window after a different return or a change of input."""
    while steps:
        step = steps.pop()
        if step.type == "expression_statement" and re.fullmatch(
            r"(?!panic\()\w+\(\w+\)", _text(step)
        ):
            continue
        if (decl := re.fullmatch(r"var (\w+) \w+", _text(step))) and decl[1] not in {item, "len"}:
            continue
        test = _field(step, "condition")
        if (
            not values
            or step.type != "if_statement"
            or _field(step, "initializer")
            or _field(step, "alternative")
            or not _plain_test(test)
        ):
            return False
        if not _excluded(test, item, values):
            steps.extend(_body(step, "consequence"))
    return True


def _separate_writers(node: Any, names: set[str]) -> bool:
    """Calls in opposite arms or exiting the same scan cannot overwrite each other."""
    paths: list[dict[Any, Any]] = []
    for call in named_descendants(node):
        if call.type != "call_expression" or _text(call, "function") not in names:
            continue
        step = call.parent
        if step.type != "expression_statement":
            return False
        exits = _text(step.next_named_sibling) == "break"
        path = {}
        while step != node:
            parent = step.parent
            if parent.type == "if_statement" and step.type == "block":
                path[parent] = step
            if parent.type == "for_statement":
                if not exits:
                    return False
                path[parent] = call
                exits = False
            if parent.type in {
                "expression_switch_statement",
                "type_switch_statement",
                "select_statement",
            }:
                return False
            step = parent
        if any(
            not any(path[key] != previous[key] for key in path.keys() & previous.keys())
            for previous in paths
        ):
            return False
        paths.append(path)
    return True


def _writer(
    ranked: list[CodeUnit],
    duplicates: Sequence[CodeUnit],
    producer: CodeUnit,
    path: tuple[int, ...],
    observed: tuple[str, str],
    query: str,
    deadline: Budget | None,
) -> tuple[int, ...]:
    method, reader, helper = (ranked[i] for i in path)
    units = _members(producer, ranked, duplicates)
    if (
        not (forward := _parse(method, 0, deadline))
        or not _preserved(forward, observed[1], adjusts=True)
        or not _delegates(reader, units, deadline)
        or not _preserved(_parse(helper, 0, deadline), observed[1], adjusts=False)
    ):
        return ()
    if not (source := _parse(producer, 0, deadline)) or not (steps := _body(source.node)):
        return ()
    result = _returned(steps[-1])
    if (
        not result
        or result.type != "selector_expression"
        or _field(result, "operand").type != "identifier"
    ):
        return ()
    local, member = _text(result, "operand"), _text(result, "field")
    bindings = [
        (step, m[1])
        for step in steps
        if step.type in {"short_var_declaration", "var_declaration"}
        and (m := re.match(rf"(?:var )?{local} :?= &(\w+){{", _text(step)))
    ]
    if len(bindings) != 1:
        return ()
    binding, typ = bindings[0]
    if not _prefix(steps[: steps.index(binding)], *_inputs(query, producer, source, forward)):
        return ()
    package = producer.symbol.partition("::")[0]
    owner = method.symbol.rpartition("::")[0]
    context = f"{package}::{typ}"
    if field_type(units, context, member, embedded=False) != owner:
        return ()
    data = _data_fields(units[context], member)
    calls = _calls(source.node, binding, result, bare_name(method.symbol), data)
    if not 1 <= len(calls) <= 4 or _package_calls(source.node, calls) != calls:
        return ()
    matches = []
    writers: set[str] = set()
    outside: set[str] = set()
    for name in calls:
        symbol = f"{package}::{name}"
        if not (pair := _chunks(ranked, duplicates, symbol, producer.path)):
            return ()
        unit, head = pair
        i = ranked.index(unit)
        if not (fn := _parse(unit, i, deadline, previous_chunk=head)):
            return ()
        base = (head or unit).start_line
        if any(
            n.type == "field_identifier" and _text(n) == bare_name(ranked[0].symbol)
            for n in named_descendants(fn.node)
        ):
            return ()
        effect = _branch(fn.node, calls, typ, member, set(observed), data)
        if effect is None:
            return ()
        # A forwarding helper may invoke a writer even without assigning a field itself.
        if effect.span or effect.writes or effect.forwards:
            writers.add(name)
        outside.update(effect.writes)
        if effect.span:
            start, end = effect.span
            if base + start < unit.start_line or base + end > unit.end_line:
                return ()
            matches.append((i, base + start, base + end))
    if (
        len(matches) != 1
        or matches[0][0] >= _POOL_KEEP
        or set(observed) <= outside
        or not _separate_writers(source.node, writers)
    ):
        return ()
    return *matches[0], producer.start_line + binding.start_point.row


async def result_writer(
    ranked: list[CodeUnit],
    query: str,
    duplicates: Sequence[CodeUnit],
    producer: CodeUnit,
    steps: tuple[int, ...],
    deadline: Budget | None,
) -> tuple[int, ...]:
    if len(steps) != 3 or max(steps) >= _POOL_KEEP or any(u.namespace for u in duplicates):
        return ()
    method, reader, helper = (ranked[i] for i in steps)
    owner = method.symbol.rpartition("::")[0]
    # Only an unrelated method on this type can yield the leading slot.
    first = ranked[0]
    lead = bare_name(first.symbol)
    if (
        any(
            u.path != producer.path or u.symbol.rpartition("::")[0] != owner
            for u in (first, method, reader, helper)
        )
        or not _declaration(first)
        or first.unit_id in {method.unit_id, reader.unit_id, helper.unit_id}
        or lead.casefold() in re.findall(r"\w+", query.casefold())
        or any(
            re.search(rf"\.\s*{re.escape(lead)}\b", _INERT.sub(" ", u.body))
            for u in (producer, method, reader, helper)
        )
        or not (fields := _observed(query, producer, method, reader, helper))
    ):
        return ()
    return await callback_lookup(
        lambda: _writer(ranked, duplicates, producer, steps, fields, query, deadline), deadline
    )


def fit_result_fields(
    page: list[CodeUnit],
    windows: dict[str, tuple[int, int]],
    group: tuple[int, ...],
    budget: int,
) -> tuple[list[CodeUnit], int] | None:
    """Try the complete package function before using just its dispatch and return."""
    positions = {u.unit_id: i for i, u in enumerate(page)}
    if not windows.keys() <= positions.keys():
        return None
    trial = page.copy()
    required = (*group, *(positions[key] for key in windows))
    for key, (start, end) in windows.items():
        i = positions[key]
        unit = page[i]
        lines = retained_source_lines(
            dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
        )
        if not lines or not unit.start_line <= start <= end <= unit.end_line:
            return None
        trial[i] = unit.model_copy(
            update={
                "body": "".join(lines[start - unit.start_line : end - unit.start_line + 1]),
                "start_line": start,
                "end_line": end,
                "granularity": "window",
                "signature": "",
                "description": "",
            }
        )
        units, used = budget_units(trial, budget, body_group=required)
        if len(units) == len(page) and all(units[j].body and not units[j].elided for j in required):
            return units, used
    return None

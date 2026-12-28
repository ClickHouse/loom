"""Recognize a callback snapshot shared by local TypeScript functions."""

from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom.file_stage_links import _text

if TYPE_CHECKING:
    from tree_sitter import Node

_NAME = r"[a-zA-Z_]\w*"


def snapshot_question(report: str, request: str) -> bool:
    """A removed callback can still run during the iteration that removed it."""
    return bool(
        re.search(r"\b(?:callback|listener|handler|subscriber)s?\b", report, re.I)
        and re.search(
            r"\b(?:remov(?:e[sd]?|ing)|unsubscrib(?:e[sd]?|ing)|cancel(?:led|s)?)\b", report, re.I
        )
        and re.search(r"\b(?:still|yet|continues?|anyway)\b", report, re.I)
        and re.fullmatch(
            r"where (?:does|can|will) (?:the |an? )?[a-z]+ "
            r"(?:snapshot|isolate|separate|copy|freeze|protect) "
            r"(?:the |its )?[a-z]+ [a-z]+(?: (?:list|collection|set|map))?"
            r"(?: from (?:changes|mutations|updates))? (?:during|on|at) (?:an? |the )?[a-z]+",
            request,
            re.I,
        )
    )


def _steps(fn: Node, field: str = "body") -> list[Node]:
    body = fn.child_by_field_name(field)
    if not body or body.type != "statement_block":
        return []
    return [s for s in body.named_children if not s.is_extra]


def _compact(node: Node | None) -> str:
    # An identifier such as newMap must stay distinct from a constructor.
    return re.sub(r"\s+", "", re.sub(r"\bnew\s+Map\b", "new:Map", _text(node)))


def _expr(step: Node) -> str:
    if step.type != "expression_statement":
        return ""
    return _compact(step).removesuffix(";")


def _binding(step: Node) -> tuple[str, str]:
    if step.type == "lexical_declaration" and step.named_child_count == 1:
        child = step.named_children[0]
        return _text(child.child_by_field_name("name")), _compact(
            child.child_by_field_name("value")
        )
    return "", ""


def _separates(fn: Node, src: str, dest: str) -> bool:
    steps = _steps(fn)
    if (
        len(steps) != 1
        or steps[0].type != "if_statement"
        or steps[0].child_by_field_name("alternative")
    ):
        return False
    test = re.sub(r"\s+", "", _text(steps[0].child_by_field_name("condition")))
    if test not in {f"({src}==={dest})", f"({dest}==={src})"}:
        return False
    op = [_expr(s) for s in _steps(steps[0], "consequence")]
    if len(op) == 1:
        return op[0] == f"{dest}=new:Map({src})"
    if len(op) != 2 or op[0] != f"{dest}=new:Map()":
        return False
    copy = re.fullmatch(
        rf"{src}\.forEach\(\(({_NAME}),({_NAME})\)=>\{{{dest}\.set\(\2,\1\);?\}}\)", op[1]
    )
    return bool(copy and len({src, dest, copy[1], copy[2]}) == 4)


def _reset(step: Node) -> str:
    """A call after the finally block runs outside the guarded operation."""
    if step.type != "try_statement" or not (final := step.child_by_field_name("finalizer")):
        return ""
    start, end = _steps(step), _steps(final)
    # Control must continue to the iterator after the cleanup. A return
    # or throw still executes finally but skips the remaining statements.
    if (
        step.child_by_field_name("handler")
        or len(start) != 2
        or len(end) != 1
        or start[1].type != "expression_statement"
        or start[1].named_child_count != 1
    ):
        return ""
    call = start[1].named_children[0]
    if call.type == "assignment_expression":
        if not (result := call.child_by_field_name("right")):
            return ""
        call = result
    if call.type != "call_expression":
        return ""
    setting = re.fullmatch(rf"({_NAME})=true", _expr(start[0]))
    return setting[1] if setting and _expr(end[0]) == setting[1] + "=false" else ""


def _invocation(steps: list[Node], src: str, dest: str) -> tuple[str, str] | None:
    # The iterator must actually call its element, not just pass it along.
    for i, (a, b) in enumerate(pairwise(steps)):
        if a.type in ("return_statement", "throw_statement"):
            return None
        local, value = _binding(a)
        if not local.isidentifier() or local in (src, dest) or value != f"({src}={dest})":
            continue
        if each := re.fullmatch(rf"{local}\.forEach\(({_NAME})=>\{{\1\(\);?\}}\)", _expr(b)):
            if _untouched(steps[:i], {src, dest}):
                return each[1], _reset(steps[i - 1]) if i else ""
            break
    return None


def _untouched(steps: list[Node], names: set[str]) -> bool:
    pending = steps.copy()
    while pending:
        node = pending.pop()
        if node.type == "identifier" and _text(node) in names:
            return False
        pending.extend(node.named_children)
    return True


def _subscription(fn: Node, guard: str, src: str, dest: str) -> bool:
    steps = _steps(fn)
    params = fn.child_by_field_name("parameters")
    if (
        not params
        or len(steps) < 3
        or steps[-1].type != "return_statement"
        or steps[-1].named_child_count != 1
    ):
        return False
    if any(s.type in ("return_statement", "throw_statement") for s in steps[:-1]):
        return False
    inputs = {_text(n.child_by_field_name("pattern")) for n in params.named_children}
    write = re.fullmatch(rf"{dest}\.set\(({_NAME}),({_NAME})\)", _expr(steps[-2]))
    if not write or write[2] not in inputs or write[1] == write[2]:
        return False
    key = write[1]
    # A locally allocated key must be the key the returned function removes.
    name, value = _binding(steps[-3])
    if name == key and re.fullmatch(_NAME + r"\+\+", value) and len(steps) >= 4:
        first = steps[-4]
    elif key in inputs:
        first = steps[-3]
    else:
        return False
    cancel = steps[-1].named_children[0]
    if (
        _expr(first) != guard + "()"
        or not _untouched(steps[: steps.index(first)], {key, src, dest, guard})
        or cancel.type not in ("function_expression", "arrow_function")
        or _text(cancel.child_by_field_name("parameters")).strip() != "()"
        or _shadowed(cancel, {key})
    ):
        return False
    tail = _steps(cancel)
    if tail and _expr(tail[-1]) == src + "=null":
        tail.pop()
    return (
        len(tail) >= 2
        and _expr(tail[-2]) == guard + "()"
        and _untouched(tail[:-2], {key, src, dest, guard})
        and _expr(tail[-1]) == f"{dest}.delete({key})"
        and not any(s.type in ("return_statement", "throw_statement") for s in tail[:-2])
    )


_BINDINGS = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_expression",
        "class_declaration",
        "abstract_class_declaration",
        "enum_declaration",
        "module",
        "internal_module",
        "variable_declarator",
        "for_in_statement",
    }
)


def _shadowed(fn: Node, names: set[str]) -> bool:
    module = fn.type == "program"
    pending = [fn]
    while pending:
        node = pending.pop()
        if node.type in ("formal_parameters", "import_statement", "import_alias"):
            text = _text(node)
            if "\\" in text or any(re.search(rf"\b{name}\b", text) for name in names):
                return True
        if node.type in _BINDINGS:
            field = "left" if node.type == "for_in_statement" else "name"
            binding = _text(node.child_by_field_name(field))
            if binding in names or (binding and not binding.isidentifier()):
                return True
        # A var in a top-level block still binds the module. Nested functions
        # and classes introduce their own scopes.
        if module and node.type in (
            "function_declaration",
            "generator_function_declaration",
            "function_expression",
            "arrow_function",
            "class_declaration",
            "abstract_class_declaration",
            "class",
            "function_signature",
            "variable_declarator",
            "method_definition",
        ):
            continue
        pending.extend(node.named_children)
    return False


class Snapshot(NamedTuple):
    collection: str
    event: str
    callback: str
    reset: str


def shared_snapshot(fn: Node) -> Snapshot | None:
    """Join local functions only through both captured maps and the same copy guard."""
    if fn.type != "function_declaration" or fn.descendant_count > 16384:
        return None
    steps = _steps(fn)
    nested = [s for s in steps if s.type == "function_declaration"]
    if not 3 <= len(nested) <= 24:
        return None
    bindings = [_binding(s) for s in steps]
    pairs = [
        (src, dest)
        for (src, new), (dest, original) in pairwise(bindings)
        if new == "new:Map()"
        and original == src
        and src != dest
        and src.isidentifier()
        and dest.isidentifier()
    ]
    if len(pairs) != 1:
        return None
    src, dest = pairs[0]
    if any(len(name) > 128 for name in (src, dest)) or re.search(
        r"\bMap\b", _text(fn.child_by_field_name("parameters"))
    ):
        return None
    if any(name == "Map" for name, _ in bindings):
        return None
    guards = [s for s in nested if _separates(s, src, dest)]
    if len(guards) != 1:
        return None
    guard = _text(guards[0].child_by_field_name("name"))
    if not guard.isidentifier() or any(
        _shadowed(s, {src, dest, guard, "Map"}) for s in nested if s != guards[0]
    ):
        return None
    if _text(guards[0].child_by_field_name("parameters")).strip() != "()":
        return None
    readers = [(s, call) for s in nested if (call := _invocation(_steps(s), src, dest))]
    writers = [s for s in nested if _subscription(s, guard, src, dest)]
    if len(readers) != 1 or len(writers) != 1 or readers[0][0] == writers[0]:
        return None
    reader, (actor, reset) = readers[0]
    if reset and ((reset, "false") not in bindings or any(_shadowed(s, {reset}) for s in nested)):
        reset = ""
    return Snapshot(src, _text(reader.child_by_field_name("name")), actor, reset)

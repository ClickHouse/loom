"""Match a TypeScript factory overload to the arguments of its delegated call."""

from __future__ import annotations

import re
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_callbacks import _shadowed, _steps
from loom.file_intent import sentences
from loom.file_options import _child, _items, _text

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_POSITION = r"(?:slot|argument|parameter|position)"
_SLOT = (
    r"(?:an? |the )?(\w+) (?:in|as) (?:the )?"
    rf"(?:second {_POSITION}|{_POSITION} (?:two|2))"
)
_WHEN = r"(?:when|if) (?:I|we)"
_CALL = re.compile(
    rf"{_WHEN} (?:call|invoke) (\w+) with {_SLOT}, "
    r"(?:what tells it|how does it (?:tell|know|decide)) at runtime "
    r"which overload (?:to use|I(?:'m| am) using)",
    re.I,
)
_DIRECT = re.compile(
    r"how does (\w+) (?:pick|choose|detect|select|identify) (?:the|an) overload at runtime "
    rf"{_WHEN} (?:pass|supply|provide) {_SLOT}",
    re.I,
)
_REPORT = re.compile(
    rf"(?:with|in|for) (\w+), (?:why|how) does {_SLOT} "
    r"work without becoming (?:the )?initial ([a-z]+)",
    re.I,
)
_ACTION = r"(?:show|explain|describe) (?:me )?how "
_ACTIVE = re.compile(
    _ACTION + r"it delegates ([a-z]+) (creation|construction) without "
    r"(?:treating|using) (?:the )?(\w+) as (?:the )?initial ([a-z]+)",
    re.I,
)
_PASSIVE = re.compile(
    _ACTION + r"(?:that|the|this) overload is (?:detected|selected|identified) at runtime "
    r"and how ([a-z]+) (creation|construction) is delegated",
    re.I,
)


def _key(name: str, callback: str, value: str) -> bytes:
    return sha256(f"{name}\0{callback}\0{value}".encode()).digest()


def overload_request(catalog: FileCatalog, query: str) -> tuple[str, bytes] | None:
    if len(query) > 256 or "overload" not in query.lower():
        return None
    parts = sentences(query)
    if len(parts) != 2 or not parts[0].asked:
        return None
    report, ask = (part.action for part in parts)
    call = _CALL.fullmatch(report) or _DIRECT.fullmatch(report)
    if call and (action := _ACTIVE.fullmatch(ask)):
        name, callback = call.groups()
        target, operation, repeated, value = action.groups()
        if callback != repeated:
            return None
    elif (slot := _REPORT.fullmatch(report)) and (action := _PASSIVE.fullmatch(ask)):
        name, callback, value = slot.groups()
        target, operation = action.groups()
    else:
        return None
    verb = "create" if operation.lower() == "creation" else "build"
    rows = catalog._owners.get(name, ())
    if name != verb + target.capitalize() or len(rows) != 1:
        return None
    owner = rows[0]
    if (
        owner.kind != "function"
        or not owner.path.endswith(".ts")
        or owner.qualified != owner.path[:-3].replace("/", ".") + "::" + name
    ):
        return None
    return owner.path, _key(name, callback, value.lower())


def _guard(step: Node) -> str:
    if step.type != "if_statement" or step.child_by_field_name("alternative"):
        return ""
    # Keep the space after typeof to distinguish an ordinary identifier.
    text = " ".join(_child(step, "condition").replace('"', "'").split())
    text = re.sub(r"\s*([()=!&|])\s*", r"\1", text)
    return re.sub(r"\b(\w+)([!=]==)undefined\b", r"typeof \1\2'undefined'", text)


def _allows_call(guard: str, first: str, callback: str) -> bool:
    """A valid first argument and an absent third must avoid each earlier throw."""
    if guard == f"(typeof {first}!=='function')":
        return True
    for clause in guard[1:-1].split("||"):
        probes = clause.removeprefix("(").removesuffix(")").split("&&")
        if f"typeof {callback}==='function'" not in probes or not all(
            re.fullmatch(r"typeof (?:\w+|arguments\[\d+\])==='function'", test) for test in probes
        ):
            return False
    return True


def _value(node: Node | None) -> str:
    if node and node.type == "as_expression":
        node = node.named_children[0]
    return _text(node) if node and node.type in ("identifier", "undefined") else ""


def _assign(step: Node) -> tuple[str, str]:
    if step.type == "expression_statement" and len(items := _items(step)) == 1:
        expr = items[0]
        if expr.type == "assignment_expression":
            return _child(expr, "left"), _value(expr.child_by_field_name("right"))
    return "", ""


def _forwards(step: Node, name: str, first: str, value: str, callback: str) -> bool:
    returned = _items(step)
    if step.type != "return_statement" or len(returned) != 1:
        return False
    call = returned[0]
    return (
        call.type == "call_expression"
        and call.child_count == 2
        and (factory := call.child_by_field_name("function")) is not None
        and factory.type == "call_expression"
        and factory.child_count == 2
        and _child(factory, "function") == callback
        and [_text(n) for n in _items(factory.child_by_field_name("arguments"))] == [name]
        and [_value(n) for n in _items(call.child_by_field_name("arguments"))] == [first, value]
    )


def overload_key(fn: Node, name: str) -> bytes | None:
    """Follow the second parameter through reassignment, clearing and forwarding."""
    if (
        fn.type != "function_declaration"
        or not name.startswith(("create", "build"))
        or fn.descendant_count > 16384
    ):
        return None
    parent = fn.parent
    if parent and parent.type == "export_statement":
        parent = parent.parent
    if not parent or parent.type != "program" or not (block := fn.child_by_field_name("body")):
        return None
    params = _items(fn.child_by_field_name("parameters"))
    if len(params) != 3 or any(p.child_by_field_name("value") for p in params):
        return None
    args = [_child(p, "pattern") for p in params]
    names = {name, "undefined", "arguments", *args}
    if len(names) != 6 or not all(s.isidentifier() and len(s) <= 128 for s in names):
        return None
    first, value, callback = args
    role = re.fullmatch(r"(?:initial|preloaded)([A-Z][a-z]+)", value)
    if not role:
        return None
    steps = _steps(fn)
    # Only validation errors may precede the transfer.
    for _ in range(4):
        if (
            not steps
            or len(check := _steps(steps[0], "consequence")) != 1
            or check[0].type != "throw_statement"
        ):
            break
        if not _allows_call(_guard(steps.pop(0)), first, callback):
            return None
    if len(steps) < 2:
        return None
    move, delegate = steps[:2]
    test = f"typeof {value}==='function'"
    missing = f"typeof {callback}==='undefined'"
    if (
        _guard(move) not in (f"({test}&&{missing})", f"({missing}&&{test})")
        or [_assign(s) for s in _steps(move, "consequence")]
        != [(callback, value), (value, "undefined")]
        or _guard(delegate)
        not in (f"(typeof {callback}!=='undefined')", f"(typeof {callback}==='function')")
    ):
        return None
    body = _steps(delegate, "consequence")
    if len(body) == 2 and _guard(body[0]) == f"(typeof {callback}!=='function')":
        rejects = _steps(body[0], "consequence")
        if len(rejects) == 1 and rejects[0].type == "throw_statement":
            body.pop(0)
    if (
        len(body) == 1
        and _forwards(body[0], name, first, value, callback)
        and not _shadowed(block, names)
        # A declaration anywhere in the module can change the cleared value.
        and not parent.has_error
        and parent.descendant_count <= 65536
        and not _shadowed(parent, {"undefined"})
    ):
        return _key(name, callback, role[1].lower())
    return None

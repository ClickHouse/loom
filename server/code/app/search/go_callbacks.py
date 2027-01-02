"""Follow an immediately invoked Go callback to its error handler."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from server.code.app.search.go_evidence import _INERT, _lines
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, is_generated_file
from server.code.app.search.state import _POOL
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract import bounded_parse, lang_go
from server.code.domain.units import CodeUnit
from server.observability import degradations

CALLBACK_STAGE = "Go callback"


def _field(node: Any, name: str) -> Any:
    return node.child_by_field_name(name) if node else None


def _text(node: Any, field: str = "") -> str:
    if field:
        node = _field(node, field)
    return node.text.decode() if node else ""


def _parts(node: Any, field: str = "") -> list[Any]:
    if field:
        node = _field(node, field)
    return [x for x in node.named_children if not x.is_extra] if node else []


def _one(node: Any, field: str = "") -> Any:
    parts = _parts(node, field)
    return parts[0] if len(parts) == 1 else None


def _body(node: Any, field: str = "body") -> list[Any]:
    return _parts(_one(node, field))


def _returned(statement: Any) -> Any:
    return _one(_one(statement)) if statement.type == "return_statement" else None


def _binding(step: Any, kind: str = "short_var_declaration") -> tuple[str, Any]:
    if not step or step.type != kind:
        return "", None
    return _text(_one(step, "left")), _one(step, "right")


def _checked(branch: Any) -> Any:
    """The expression guarded by a non-nil check."""
    test = _field(branch, "condition")
    if branch.type != "if_statement" or _text(test, "operator") != "!=":
        return None
    a, b = _field(test, "left"), _field(test, "right")
    return a if b.type == "nil" else b if a.type == "nil" else None


class _Function(NamedTuple):
    position: int
    receiver: str
    node: Any
    source: bytes

    def method(self, call: Any, objects: set[str], *, with_args: bool = False) -> str:
        # go_callee keeps only the last selector. Reject a.b.f() when we need b.f().
        obj = _field(_field(call, "function"), "operand")
        if not obj or obj.type != "identifier" or (not with_args and _parts(call, "arguments")):
            return ""
        name, receiver = lang_go.go_callee(call, self.source)
        return name if receiver in objects else ""


def _parse(
    unit: CodeUnit, index: int, deadline: Budget | None, *, previous_chunk: CodeUnit | None = None
) -> _Function | None:
    if deadline is not None and not deadline.left_ms():
        return None
    if unit.kind != "function" or not (lines := _lines(unit)):
        return None
    if previous_chunk is not None:
        if not (prefix := _lines(previous_chunk)):
            return None
        lines = prefix + lines
    # Allow the first grammar import before limiting time waiting for a busy indexer.
    try:
        source = "".join(lines).encode()
        parser = lang_go._parser()
        previous = bounded_parse.LOCK_WAIT.get()
        wait = bounded_parse.LockWait(0.005)
        if deadline:
            wait.deadline = min(wait.deadline, deadline.until)
        token = bounded_parse.LOCK_WAIT.set(
            previous if previous and previous.deadline < wait.deadline else wait
        )
        try:
            root = bounded_parse.parse(parser, source).root_node
        finally:
            bounded_parse.LOCK_WAIT.reset(token)
    except Exception:  # noqa: BLE001 — a missing or busy parser must not interrupt search
        degradations.partial("code_index", "go_callback_unread")
        return None
    if root.has_error or not (node := _one(root)) or not _field(node, "body"):
        return None
    param = _one(node, "receiver")
    obj, name = _text(param, "name"), _text(node, "name")
    if node.type == "method_declaration" and obj not in {"", "_"}:
        name = f"{_text(param, 'type').removeprefix('*')}::{name}"
    elif node.type != "function_declaration":
        return None
    return _Function(index, obj, node, source) if unit.symbol.partition("::")[2] == name else None


def _fallback(guard: Any) -> bool:
    """Allow earlier returns of an override, without rebinding the captured receiver."""
    body = _body(guard, "consequence")
    if _field(guard, "initializer") or _field(guard, "alternative") or len(body) != 1:
        return False
    return bool(
        (value := _returned(body[0]))
        and value.type in {"selector_expression", "call_expression", "identifier"}
    )


def _invocation(entry: _Function, factory: _Function, name: str) -> tuple[Any, Any] | None:
    statements = _body(entry.node)
    if len(statements) == 2 and _text(_returned(statements[-1])) == "nil":
        statements.pop()
    if len(statements) != 1 or statements[0].type != "expression_statement":
        return None
    call = _one(statements[0])
    if entry.method(_field(call, "function"), {entry.receiver}) != name:
        return None
    body = _body(factory.node)
    if not body or not (literal := _returned(body.pop())) or literal.type != "func_literal":
        return None
    if not all(_fallback(guard) for guard in body):
        return None
    args, params = _parts(call, "arguments"), _parts(literal, "parameters")
    if not args and not params:
        return literal, _one(factory.node, "receiver")
    if len(args) != len(params) or not args or _text(args[0]) != entry.receiver:
        return None
    if any(
        a.type != "identifier" and not (a.type == "composite_literal" and not _parts(a, "body"))
        for a in args[1:]
    ):
        return None
    if _text(params[0], "type") != _text(_one(entry.node, "receiver"), "type"):
        return None
    return literal, params[0]


def _failure(factory: _Function, literal: Any, param: Any) -> tuple[str, str] | None:
    """Track the receiver, the local function (if any), and its checked error."""
    obj = _text(param, "name")
    steps = _body(literal)
    if obj in {"", "_"} or not steps or len(steps) > 6:
        return None
    branch = steps.pop()
    actions = _body(branch, "consequence")
    if (
        _field(branch, "alternative")
        or len(actions) != 1
        or actions[0].type != "expression_statement"
    ):
        return None
    handler = _one(actions[0])
    err, invocation = _binding(_field(branch, "initializer") or (steps.pop() if steps else None))
    if (
        err in {"", "_", obj}
        or _text(_checked(branch)) != err
        or _text(_one(handler, "arguments")) != err
        or not invocation
        or invocation.type != "call_expression"
    ):
        return None
    getter = _field(invocation, "function")
    local = ""
    if getter.type == "identifier":
        local = _text(getter)
        bound, getter = _binding(steps.pop() if steps else None)
        if bound != local or local in {obj, err, "_"}:
            return None
    objects = {obj}
    for step in steps:
        alias, value = _binding(step)
        if (
            alias
            and _text(param, "type").startswith("*")
            and _text(value) == obj
            and alias not in {obj, err, local, "_"}
            and len(objects) == 1
        ):
            objects.add(alias)
        elif step.type != "expression_statement" or not factory.method(_one(step), objects):
            return None
    if any(
        _text(arg) not in objects and not factory.method(arg, objects)
        for arg in _parts(invocation, "arguments")
    ):
        return None
    get = factory.method(getter, objects)
    report = factory.method(handler, objects, with_args=True)
    return (get, report) if get and report else None


_Resolve = Callable[[str], _Function | None]


def _constructor(setter: _Function, field: str) -> str:
    # A value receiver assigns the field on a copy.
    if not _text(_one(setter.node, "receiver"), "type").startswith("*"):
        return ""
    param = _text(_one(setter.node, "parameters"), "name")
    body = _body(setter.node)
    target = f"{setter.receiver}.{field}"
    if len(body) == 2 and body[0].type == "if_statement":
        guard = body.pop(0)
        clear = _body(guard, "consequence")
        if _field(guard, "alternative") or _field(guard, "initializer") or len(clear) != 2:
            return ""
        dest, value = _binding(clear[0], "assignment_statement")
        if clear[1].type != "return_statement" or dest != target or _text(value) != "nil":
            return ""
    dest, call = _binding(body[0] if len(body) == 1 else None, "assignment_statement")
    if dest != target or _text(_one(call, "arguments")) != param or not param:
        return ""
    name, obj = lang_go.go_callee(call, setter.source)
    return name if not obj and len({"", "_", setter.receiver, param, name}) == 5 else ""


def _installs(fn: _Function, member: str) -> bool:
    body = _body(fn.node)
    if fn.receiver or len(body) != 1:
        return False
    value = _returned(body[0])
    typ = _text(fn.node, "result")
    if _text(value, "operator") == "&":
        value = _field(value, "operand")
        if not typ.startswith("*"):
            return False
        typ = typ[1:]
    if not value or value.type != "composite_literal" or _text(value, "type") != typ:
        return False
    fields = [e for e in _parts(value, "body") if _text(e, "key") == member]
    if len(fields) != 1:
        return False
    func = _one(fields[0], "value")
    steps = _body(func)
    return bool(
        func
        and func.type == "func_literal"
        and _text(func, "result") == "error"
        and steps
        and (call := _returned(steps[-1]))
        and call.type == "call_expression"
    )


def _setter(units: Sequence[CodeUnit], owner: str, field: str) -> str:
    """A keyed or positional initializer can supply the field without a setter."""
    keyed = re.compile(rf"\b{re.escape(field)}\s*:")
    # A result type before the opening brace of a function is not a literal.
    positional = re.compile(
        rf"(?:^|[&=,:(\{{\[]|<-|\breturn|\bcase)\s*{re.escape(owner)}\s*{{(?!\s*(?:}}|\w+\s*:))",
        re.M,
    )
    # Slices, arrays and maps let an element omit its type and even its '&'.
    collection = re.compile(rf"\]\s*(?:\*\s*)?{re.escape(owner)}\b")
    element = re.compile(r"[{,:]\s*\{(?!\s*(?:}|\w+\s*:))")
    writes = re.compile(rf"\.\s*{re.escape(field)}\b(?:\s*\.\s*\w+)?\s*(?:,|=(?!=))")
    setter = ""
    for unit in units:
        if len(unit.body) > MAX_BODY_CHARS:
            return ""
        if field not in unit.body and (owner not in unit.body or "{" not in unit.body):
            continue
        # Comments separate tokens. A quoted value still occupies a field.
        text = _INERT.sub(lambda m: " " if m[0].startswith("/") else "0", unit.body)
        if (
            keyed.search(text)
            or positional.search(text)
            or (collection.search(text) and element.search(text))
        ):
            return ""
        if writes.search(text):
            if setter or not unit.symbol:
                return ""
            setter = bare_name(unit.symbol)
    return setter


def _renderer(units: Sequence[CodeUnit], getter: str, resolve: _Resolve) -> int | None:
    """A getter returns a function field. A single setter must supply its constructor."""
    if not (get := resolve(getter)) or not get.receiver or not (body := _body(get.node)):
        return None
    if _parts(get.node, "parameters") or _text(_field(get.node, "result"), "result") != "error":
        return None
    branch = body[0]
    checked = _checked(branch)
    field = _text(checked, "field")
    returns = _body(branch, "consequence")
    if (
        not field
        or _text(checked, "operand") != get.receiver
        or len(returns) != 1
        or _field(branch, "initializer")
    ):
        return None
    selection = _returned(returns[0])
    member = _text(selection, "field")
    if not member or _text(selection, "operand") != _text(checked):
        return None
    owner = _text(_one(get.node, "receiver"), "type").removeprefix("*")
    if not (candidate := _setter(units, owner, field)) or not (setter := resolve(candidate)):
        return None
    if (
        (name := _constructor(setter, field))
        and (constructor := resolve(name))
        and _installs(constructor, member)
    ):
        return constructor.position
    return None


def _writer(handler: _Function) -> str:
    """A one-statement wrapper can pass the formatted error to another method."""
    body = _body(handler.node)
    param = _text(_one(handler.node, "parameters"), "name")
    if param in {"", "_"} or len(body) != 1 or body[0].type != "expression_statement":
        return ""
    call = _one(body[0])
    arg = _one(call, "arguments")
    if arg and arg.type == "call_expression":
        arg = _one(arg, "arguments")
        if arg and arg.type == "variadic_argument":
            arg = _one(arg)
    return handler.method(call, {handler.receiver}, with_args=True) if _text(arg) == param else ""


def select_callback(
    ranked: list[CodeUnit],
    method_index: int,
    factory_index: int,
    hidden: Sequence[CodeUnit] = (),
    deadline: Budget | None = None,
) -> tuple[int, ...]:
    """Return at most two extra indices for a verified method and its direct call."""
    method, factory = ranked[method_index], ranked[factory_index]
    owner = method.symbol.rpartition("::")[0]
    name = bare_name(factory.symbol)
    if (
        len(ranked) + len(hidden) > 3 * _POOL
        or factory.path != method.path
        or factory.symbol != f"{owner}::{name}"
        or not (entry := _parse(method, method_index, deadline))
        or not (action := _parse(factory, factory_index, deadline))
        or not (invocation := _invocation(entry, action, name))
        or not (failure := _failure(action, *invocation))
    ):
        return ()
    getter, report = failure
    units = [*ranked, *hidden]
    names = [bare_name(unnumbered(u.symbol)) if u.path.endswith(".go") else "" for u in units]
    package = owner.partition("::")[0]
    directory = method.path.rpartition("/")[0]
    used = [method, factory]

    def resolve(leaf: str) -> _Function | None:
        if names.count(leaf) != 1 or (i := names.index(leaf)) >= len(ranked):
            return None
        unit = ranked[i]
        if (
            unit.path.rpartition("/")[0] != directory
            or _noise_path(unit.path, prose=True)
            or is_generated_file(unit.path)
            or any(
                u.path == unit.path
                and u.start_line <= unit.end_line
                and u.end_line >= unit.start_line
                for u in used
            )
            or not (decl := _parse(unit, i, deadline))
        ):
            return None
        scope = owner if decl.receiver else package
        if unit.symbol != f"{scope}::{leaf}" or (decl.receiver and unit.path != method.path):
            return None
        used.append(unit)
        return decl

    if not (handler := resolve(report)) or not handler.receiver:
        return ()
    local = [
        u
        for u in units
        if u.path.endswith(".go")
        and u.path.rpartition("/")[0] == directory
        # A package variable can initialize the field outside any named unit.
        and (not u.symbol or u.symbol.partition("::")[0] == package)
    ]
    if (renderer := _renderer(local, getter, resolve)) is not None:
        return handler.position, renderer
    if (call := _writer(handler)) and (writer := resolve(call)) and writer.receiver:
        return handler.position, writer.position
    return (handler.position,)


async def extend_callback(
    ranked: list[CodeUnit],
    direct: tuple[int, ...],
    hidden: Sequence[CodeUnit],
    deadline: Budget | None,
) -> tuple[int, ...]:
    """Keep the direct call when optional callback parsing runs out of time."""
    if len(direct) != 2 or ")(" not in ranked[direct[0]].body:
        return direct
    extra = await callback_lookup(
        lambda: select_callback(ranked, direct[0], direct[1], hidden, deadline), deadline
    )
    return direct + extra


async def callback_lookup(
    check: Callable[[], tuple[int, ...]], deadline: Budget | None
) -> tuple[int, ...]:
    """Parse optional callback evidence off the request thread within its budget."""
    if deadline and not deadline.left_ms():
        deadline.drop(CALLBACK_STAGE)
        return ()
    timer = asyncio.timeout(deadline.left_ms() / 1000 if deadline else None)
    try:
        # A worker can finish after its caller stops waiting. Only take notes
        # from a lookup that finishes within the request budget.
        with degradations.scoped() as notes:
            async with timer:
                extra = await asyncio.to_thread(check)
    except TimeoutError:
        if deadline and (timer.expired() or not deadline.left_ms()):
            deadline.drop(CALLBACK_STAGE)
        else:
            degradations.partial("code_index", "go_callback_unread")
        return ()
    if deadline and not deadline.left_ms():
        deadline.drop(CALLBACK_STAGE)
        return ()
    degradations.restore(notes)
    return extra

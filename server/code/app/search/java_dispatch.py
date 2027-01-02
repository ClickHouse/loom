"""Follow the arguments from a Java reader to a configured input check."""

from __future__ import annotations

import re
from typing import NamedTuple

from server.code.app.search.java_context import _argument, _compatible, _Method, _method
from server.code.app.search.java_members import _INERT, _closes_block
from server.code.app.search.java_wrapper import _source
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.domain.anchor import unnumbered
from server.code.domain.extract.call_guards import _balanced_outer
from server.code.domain.units import CodeUnit

INDIRECT = re.compile(r"\b(?:try|catch|finally)\b|->")


class Routes(NamedTuple):
    methods: list[_Method]
    pool: list[CodeUnit]
    fields: dict[str, set[str]]
    assignments: dict[str, set[tuple[str, str]]]
    base: str
    concrete: str

    def receiver_type(self, name: str) -> str:
        types = self.fields.get(name)
        return next(iter(types)) if types and len(types) == 1 else ""

    def compatible(self, name: str) -> bool:
        # A receiver bound by a separate assignment can refer to another rule.
        return name not in self.assignments and self.accepts(self.receiver_type(name))

    def accepts(self, kind: str) -> bool:
        bare = self.base.partition("<")[0]
        return kind in {
            self.base,
            bare,
            bare + "<?>",
            self.concrete,
        }


def _lookup(routes: Routes, action: _Method, target: str) -> bool:
    """A registry can expose the declared base or its immediate parent."""
    reader = routes.pool[action.index].path
    base = routes.base.partition("<")[0]
    path = reader.removesuffix(action.owner + ".java") + base + ".java"
    parents: set[str] = set()
    returns: set[str] = set()
    for unit in routes.pool:
        if unit.path == reader and target in unit.body:
            returns.update(
                re.findall(
                    rf"(?<![\w.])([A-Z]\w*(?:<[\w?, ]+>)?)\s+{target}\s*\(",
                    _INERT.sub(" ", unit.body),
                )
            )
        if unit.path == path and unit.kind == "class_skeleton" and len(unit.body) <= MAX_BODY_CHARS:
            parents.update(
                re.findall(
                    rf"\bclass\s+{base}(?:<[\w?, ]+>)?\s+extends\s+([A-Z]\w*)\b",
                    _INERT.sub(" ", unit.body),
                )
            )
    if len(returns) != 1:
        return False
    kind = returns.pop()
    return routes.accepts(kind) or parents == {kind.removesuffix("<?>")}


def routes_for(
    action: _Method, methods: list[_Method], pool: list[CodeUnit], base: str, concrete: str
) -> Routes | None:
    path = pool[action.index].path
    fields: dict[str, set[str]] = {}
    assignments: dict[str, set[tuple[str, str]]] = {}
    for unit in pool:
        if unit.path != path:
            continue
        if len(unit.body) > MAX_BODY_CHARS:
            return None
        # Leave a marker for a literal argument. Removing it would change arity.
        body = _INERT.sub(lambda m: " " if m[0].startswith("/") else "#", unit.body)
        if unit.kind != "function":
            for kind, member in re.findall(
                r"(?<![\w.])([A-Z]\w*(?:<[\w?, ]+>)?)\s+([a-z]\w*)\s*(?=[=;])", body
            ):
                fields.setdefault(member, set()).add(kind)
        for member, factory, args in re.findall(
            r"\b([a-z]\w*)\s*=(?!=)\s*(?:([a-z]\w*)\s*(\([^;{}]*\))\s*;)?", body
        ):
            call = (factory, args[1:-1].strip()) if args and _balanced_outer(args) else ("", "")
            assignments.setdefault(member, set()).add(call)
    return Routes(methods, pool, fields, assignments, base, concrete)


def _assigned_override(
    routes: Routes, reader: str, path: str, owner: str, assigned: set[tuple[str, str]]
) -> str:
    """Resolve one imported factory with literal arguments and no visible overload."""
    if len(assigned) != 1:
        return ""
    factory, args = next(iter(assigned))
    if not factory or (
        args and not re.fullmatch(r"(?:true|false|-?\d+)(?:\s*,\s*(?:true|false|-?\d+))*", args)
    ):
        return ""
    imported = False
    candidates = []
    for i, unit in enumerate(routes.pool):
        if unit.path not in {reader, path}:
            continue
        if unit.kind == "function":
            if unnumbered(unit.symbol).rpartition(".")[2] == factory:
                if unit.path == reader:
                    return ""
                candidates.append((i, unit))
        elif unit.path == reader:
            body = _INERT.sub(" ", unit.body)
            if re.search(rf"\b(?:[A-Z]\w*|void) +{factory} *\(", body):
                return ""
            if re.search(rf"\bimport static [\w.]+\.{owner}\.(?:\*|{factory}) *;", body):
                imported = True
    if not imported or len(candidates) != 1:
        return ""
    index, unit = candidates[0]
    match = re.fullmatch(
        rf"(static {owner} {factory} *\([^()]*\)) *{{ *return new {owner} *\( *\) *{{ "
        r"(@Override .+}) *} *; *}",
        _source(unit, factory),
    )
    if not match or not _compatible(_Method(index, owner, factory, match[1], match[2]), args):
        return ""
    return match[2]


def _route_source(action: _Method, direct: tuple[str, str], routes: Routes) -> str:
    """Require the actual receiver's method or the override in its assigned factory."""
    member, name = direct
    owner = routes.receiver_type(member)
    if not owner:
        return ""
    reader = routes.pool[action.index].path
    path = reader.removesuffix(action.owner + ".java") + owner + ".java"
    if assigned := routes.assignments.get(member):
        return _assigned_override(routes, reader, path, owner, assigned)
    bodies = []
    for i, unit in enumerate(routes.pool):
        if unit.path != path or unit.kind != "function":
            continue
        if (method := _method(i, unit)) and method.name == name:
            bodies.append(method.declaration + "{" + method.body)
    return bodies[0] if len(bodies) == 1 else ""


def _forwards(callback: str, name: str, types: tuple[str, str, str], handler: _Method) -> bool:
    """Match a call back to the same reader with the same token and result."""
    head, _, body = callback.partition("{")
    if not _closes_block(body) or re.search(r"->|\b(?:class|interface|record)\b", body):
        return False
    parameters = " *, *".join(rf"{kind} (\w+)" for kind in types)
    signature = re.fullmatch(
        rf"(?:@Override )?(?:(?:public|protected) )?(?:final )?void {name} *\( *{parameters} *\) *",
        head,
    )
    if not signature or any(re.search(rf"\b{arg} *=(?!=)", body) for arg in signature.groups()):
        return False
    caller, token, result = signature.groups()
    call = re.search(
        rf"(?<![\w.]){caller}\.{handler.name} *\( *(?:(\w+) *, *)?{token} *, *{result} *\) *;",
        body,
    )
    if not call:
        return False
    # A callback inside a try block can swallow the exception. An earlier,
    # completed block in the same handler cannot catch this call.
    prefix = body[: call.start()]
    if prefix.count("{") != prefix.count("}") or not re.search(r"(?:^|[;}]) *$", prefix):
        return False
    params = handler.declaration.partition("(")[2].split(",")[:-2]
    if not call[1]:
        return not params
    if len(params) != 1 or not re.fullmatch(r" *\w+ \w+ *", params[0]):
        return False
    kind = params[0].split()[0]
    return bool(re.search(rf"\b{kind} {call[1]} *=", body[: call.start()]))


def _member_target(method: _Method, before: str, *, lookup: bool) -> str:
    # A class call, another object's field or a local with the same name
    # cannot stand in for an instance member of the configured reader.
    args = r"(?: *\( *[\w.]+ *\))?" if lookup else ""
    target = re.search(rf"(?<![\w.$])(?:this\.)?([a-z]\w*){args}$", before)
    if not target or re.search(rf"\b{target[1]}\b", method.declaration + before[: target.start()]):
        return ""
    return target[1]


def _direct(action: _Method, result: str, token: str) -> tuple[str, str] | None:
    calls = list(re.finditer(rf"\.(\w+) *\( *this *, *(\w+) *, *{result} *\) *;", action.body))
    if len(calls) != 1:
        return None
    call = calls[0]
    # Only a declared local or a loop binding identifies the middle argument's type.
    prefix = action.body[: call.start()]
    if not (receiver := _member_target(action, prefix, lookup=False)):
        return None
    binding = rf"(?:final )?{token} {call[2]} *"
    # A loop variable leaves scope at the end of its single statement.
    if not re.search(rf"(?:^|;) *{binding}=(?!=)", prefix) and not re.search(
        rf"\bfor *\( *{binding}: *[^;()]+ *\) *[\w.]+$", prefix
    ):
        return None
    return receiver, call[1]


def _matches_tail(caller: _Method, parameters: list[str], tail: str) -> bool:
    arguments = tail.split(",")[1:]
    if len(arguments) != len(parameters):
        return False
    for parameter, argument in zip(parameters, arguments, strict=True):
        kind = parameter.split()[0]
        value = argument.strip()
        if value in {"true", "false", "null"} or value.isdecimal():
            if not _argument(kind, value):
                return False
        elif not re.search(rf"[(,] *(?:final )?{kind} {value} *(?=[,)])", caller.declaration):
            return False
    return True


def _invoked(
    action: _Method,
    direct: tuple[str, str],
    types: tuple[str, str, str],
    dispatcher: _Method,
    routes: Routes,
) -> bool:
    """Look for a matching call on the reader or in its argument handlers."""
    name = dispatcher.name
    extra = dispatcher.declaration.split(",")[3:]
    if direct[1] == name:
        return not extra and routes.compatible(direct[0])
    callback = _route_source(action, direct, routes)
    if not callback:
        return False
    _, token, returned = types
    for method in routes.methods:
        if method.owner != action.owner or INDIRECT.search(method.body):
            continue
        params = re.search(rf"\b{token} (\w+) *, *{returned} (\w+) *\)", method.declaration)
        if not params or re.search(rf"\b(?:{params[1]}|{params[2]}) *=(?!=)", method.body):
            continue
        call = re.search(
            rf"\.{name} *\( *this *, *{params[1]} *, *{params[2]}\b((?: *, *\w+)*) *\) *;",
            method.body,
        )
        if (
            call
            and (target := _member_target(method, method.body[: call.start()], lookup=True))
            and (
                _lookup(routes, action, target)
                if method.body[: call.start()].endswith(")")
                else routes.compatible(target)
            )
            and _forwards(callback, direct[1], types, method)
            and _matches_tail(method, extra, call[1])
        ):
            return True
    return False


def dispatch(
    action: _Method,
    result: str,
    types: tuple[str, str, str],
    name: str,
    routes: Routes,
) -> bool:
    """The public operation or the declared base must pass the caller and its result."""
    direct = _direct(action, result, types[1])
    if not direct:
        return False
    if direct[1] == name:
        return routes.compatible(direct[0])
    parameters = " *, *".join(rf"{kind} (\w+)" for kind in types)
    for method in routes.methods:
        if method.owner != routes.base.partition("<")[0] or INDIRECT.search(method.body):
            continue
        values = re.fullmatch(
            rf"(?:@Override )?(?:(?:public|protected) )?final void \w+ *\( *{parameters}"
            r"(?: *, *\w+ \w+)* *\) *",
            method.declaration,
        )
        if values:
            if any(re.search(rf"\b{param} *=(?!=)", method.body) for param in values.groups()):
                continue
            args = " *, *".join(values.groups())
            if re.search(
                rf"(?<![\w.])(?:this\.)?{name} *\( *{args} *\) *;", method.body
            ) and _invoked(action, direct, types, method, routes):
                return True
    return False

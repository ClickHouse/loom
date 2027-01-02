"""Find the Python handlers registered for the literal keys in an example."""

from __future__ import annotations

import ast
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search import public_import
from server.code.app.search.factory_export import _returns_class
from server.code.app.search.factory_member import _wildcard
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import (
    _source_mention,
    asks_for_implementation,
    is_generated_file,
)
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_context_manager import _arguments, _owner_rebound
from server.code.app.search.python_operations import _consistent, _methods, _names_owner
from server.code.app.search.ranked_python import (
    adjacent_source,
    plain_function,
    production_source,
    source_lines,
)
from server.code.app.search.receiver_methods import _base, _method, _overload
from server.code.app.search.related_methods import _eligible, _order, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import STATEMENT_FLOOR_S
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_member_reads import (
    _binding_nodes,
    _child_scopes,
    _definitions,
    _global_rebindings,
)
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit
from server.observability import degradations

_TABLE_ROLES = {"handlers", "callbacks", "validators", "processors", "rules", "routes", "dispatch"}


def _before_setup(stmts: list[ast.stmt], setup: ast.Assign) -> bool:
    """A callback description can test a string unrelated to the factory or its arguments."""
    reserved = {n.id for n in ast.walk(setup) if isinstance(n, ast.Name)}
    inputs: set[str] = set()
    for stmt in stmts:
        match stmt:
            case ast.Expr(value=ast.Name(id=name)) if name not in reserved:
                inputs.add(name)
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id=receiver), attr=op), args=args, keywords=[]
                )
            ) if (
                receiver in inputs
                and op in vars(str)
                and (op.startswith("is") or op in {"startswith", "endswith"})
                and all(isinstance(arg, ast.Constant) for arg in args)
            ):
                continue
            case _ if any(isinstance(n, ast.Call) for n in ast.walk(stmt)):
                return False
    return True


def _overrides_table(call: ast.Call, positional: list[ast.arg]) -> bool:
    """Both the constructor and the entry method can replace the registered map."""
    named = {k.arg for k in call.keywords if k.arg}
    if len(named) != len(call.keywords) or any(isinstance(a, ast.Starred) for a in call.args):
        return True
    named.update(p.arg for p in positional[: len(call.args)])
    return any(name.rsplit("_", 1)[-1] in _TABLE_ROLES for name in named)


def _example(
    query: str, page: list[CodeUnit], hidden: list[CodeUnit]
) -> tuple[ast.Call, CodeUnit] | None:
    parts = query.split("`")
    if len(parts) % 2 == 0 or any(not p.strip() or "#" in p for p in parts[1::2]):
        return None
    text = "\n".join(p.strip() for p in parts[1::2])
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None
    match [s for s in tree.body if not isinstance(s, ast.Expr)]:
        case [
            ast.Assign(
                targets=[ast.Name(id=var)],
                value=ast.Call(func=ast.Name(id=name), args=[ast.Dict() as data]) as call,
            ) as setup
        ]:
            pass
        case _:
            return None
    # Only follow a call on the assigned object, optionally wrapped in a named function.
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == var]
    bindings = binding_counts(ast.walk(tree))
    if (
        len(uses) != 2
        or bindings[var] != 1
        or bindings[name]
        or _overrides_table(call, [])
        or any(not isinstance(k.value, (ast.Name, ast.Constant)) for k in call.keywords)
        or any(
            isinstance(n, (ast.NamedExpr, ast.comprehension, ast.Lambda)) for n in ast.walk(tree)
        )
        or any(
            not isinstance(n, (ast.Dict, ast.List, ast.Tuple, ast.Constant, ast.Load))
            for n in ast.walk(data)
        )
    ):
        return None
    index = tree.body.index(setup)
    # An earlier call can change the class table before construction.
    if not _before_setup(tree.body[:index], setup):
        return None
    after = tree.body[index + 1 :]
    calls = [n for stmt in after for n in ast.walk(stmt) if isinstance(n, ast.Call)]
    root = bare_name(page[0].symbol)
    module = module_scope(page[0].path).removeprefix("src.")
    match calls:
        case [ast.Call(func=ast.Attribute(value=ast.Name(id=obj), attr=method)) as action] if (
            obj == var and method == root and page[0].symbol.count("::") == 2
        ):
            entry = page[0]
        case [
            ast.Call(func=outer, args=[ast.Call() as inner], keywords=[]),
            ast.Call(func=ast.Attribute(value=ast.Name(id=obj), attr=method)) as action,
        ] if (
            obj == var
            and inner is action
            and ast.get_source_segment(text, outer) in {root, f"{module}.{root}"}
        ):
            entries = [
                u
                for u in page
                if u.kind == "function"
                and u.symbol.count("::") == 2
                and bare_name(u.symbol) == method
                and production_source(u, methods=True)
            ]
            if len(entries) != 1:
                return None
            entry = entries[0]
        case _:
            return None
    fn = plain_function(entry, hidden)
    params = (fn.args.posonlyargs + fn.args.args)[1:] if fn else []
    # Beyond the example input, each argument needs a known parameter.
    if len(action.args) > (len(params) if fn else 1):
        return None
    return None if _overrides_table(action, params) else (call, entry)


def _items(mapping: ast.Dict) -> dict[str, ast.expr]:
    # Memo keys and cursors fold whitespace even inside the caller's literal.
    items = {
        k.value: v
        for k, v in zip(mapping.keys, mapping.values, strict=True)
        if isinstance(k, ast.Constant)
        and isinstance(k.value, str)
        and not any(c.isspace() for c in k.value)
    }
    return items if len(items) == len(mapping.keys) else {}


def _targets(data: ast.expr, table: ast.Dict) -> dict[str, tuple[str, str]]:
    # A dictionary under an unrelated option can contain keys that look like operations.
    handlers = _items(table)
    found: dict[str, tuple[str, str]] = {}
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, (ast.List, ast.Tuple)):
            pending.extend(reversed(value.elts))
        elif isinstance(value, ast.Dict):
            items = _items(value)
            if not items and value.keys:
                return {}
            for key, child in items.items():
                if key not in handlers:
                    continue
                match handlers[key]:
                    case ast.Attribute(value=ast.Name(id=module), attr=fn):
                        found[key] = module, fn
                        pending.append(child)
                    case _:
                        return {}
    return found


def _handler_table(options: list[ast.keyword]) -> tuple[str, ast.Dict] | None:
    if any(not k.arg for k in options) or len({k.arg for k in options}) != len(options):
        return None
    dynamic = [k for k in options if not isinstance(k.value, ast.Constant)]
    # Even a lone dictionary can be metadata or defaults for a computed map.
    tables = [k for k in dynamic if k.arg and k.arg.rsplit("_", 1)[-1] in _TABLE_ROLES]
    if len(tables) != 1 or not tables[0].arg or not isinstance(tables[0].value, ast.Dict):
        return None
    for option in dynamic:
        if option is tables[0] or isinstance(option.value, ast.Attribute):
            continue
        value = option.value
        if not (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and not value.keywords
            and all(isinstance(arg, ast.Constant) for arg in value.args)
        ):
            return None
    return tables[0].arg, tables[0].value


def _factory_source(
    units: list[CodeUnit], registration: CodeUnit, name: str
) -> ast.FunctionDef | None:
    """A factory defining a class can span several adjacent ranked pieces."""
    symbol = f"{module_scope(registration.path)}::{name}"
    parts = sorted(
        (u for u in units if u.path == registration.path and unnumbered(u.symbol) == symbol),
        key=lambda u: u.start_line,
    )
    if not parts or sum(len(u.body) for u in parts) > 4 * MAX_BODY_CHARS:
        return None
    statements = _statements(units, registration.path, {name}, registration)
    if statements is None or any(binding_counts(_binding_nodes(t))[name] for _, t in statements):
        return None
    source: list[str] = []
    end = 0
    for u in parts:
        if (
            u.symbol != symbol
            or u.kind != "function"
            or (end and u.start_line != end + 1)
            or u.body.startswith(continuation_prefixes()) != bool(end)
            or not (lines := source_lines(u))
        ):
            return None
        if source:
            marker, _, content = u.body.partition("\n")
            headers = {prefix + source[0].strip()[:160] for prefix in continuation_prefixes()}
            if marker not in headers or not source[-1].endswith("\n") or content != "".join(lines):
                return None
        end = u.end_line
        source.extend(lines)
    if end >= registration.start_line:
        return None
    try:
        body = ast.parse("".join(source)).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    match body:
        case [ast.FunctionDef(name=fn, decorator_list=[]) as factory] if fn == name:
            return factory
    return None


@dataclass(frozen=True, slots=True)
class _Factory:
    nodes: list[ast.AST]
    parameter: str
    class_field: str
    forwarded: set[str]

    @property
    def field(self) -> str:
        return self.class_field or self.parameter


def _passed(fn: ast.FunctionDef, call: ast.Call, *, bound: bool = False) -> set[str]:
    """Only unchanged parameters in their original slots or same-name keywords pass through."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(not k.arg for k in call.keywords):
        return set()
    params = fn.args.posonlyargs + fn.args.args + fn.args.kwonlyargs
    passed = {
        p.arg
        for p, value in zip(params[int(bound) :], call.args, strict=False)
        if isinstance(value, ast.Name) and value.id == p.arg
    }
    passed.update(
        k.value.id for k in call.keywords if isinstance(k.value, ast.Name) and k.arg == k.value.id
    )
    counts = binding_counts(ast.walk(fn))
    return {
        p.arg for p in fn.args.args + fn.args.kwonlyargs if p.arg in passed and counts[p.arg] == 1
    }


def _generated_fields(cls: ast.ClassDef) -> set[str]:
    """A generated initializer accepts ordinary annotated fields without a converter or alias."""
    if len(cls.decorator_list) != 1:
        return set()
    decorator = cls.decorator_list[0]
    if isinstance(decorator, ast.Call):
        if decorator.args or any(
            not k.arg
            or not isinstance(k.value, ast.Constant)
            or (k.arg == "init" and k.value.value is not True)
            for k in decorator.keywords
        ):
            return set()
        decorator = decorator.func
    match decorator:
        case ast.Name(id="dataclass" | "define") | ast.Attribute(attr="dataclass" | "define"):
            pass
        case _:
            return set()
    fields = set()
    for stmt in cls.body:
        if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
            continue
        if any(
            isinstance(n, ast.Name)
            and n.id in {"ClassVar", "InitVar"}
            or isinstance(n, ast.Attribute)
            and n.attr in {"ClassVar", "InitVar"}
            or isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            for n in ast.walk(stmt.annotation)
        ):
            continue
        match stmt.value:
            case None | ast.Constant():
                pass
            case ast.Call(
                func=ast.Name(id="field") | ast.Attribute(attr="field"), args=[], keywords=options
            ) if all(
                k.arg in {"default", "default_factory", "repr", "kw_only", "compare"}
                for k in options
            ):
                pass
            case _:
                continue
        fields.add(stmt.target.id)
    return fields


def _field_write(stmt: ast.stmt, job: str, table: str) -> bool:
    """An unrelated field can be initialized without exposing the job to a mutator."""
    match stmt:
        case ast.Assign(targets=[ast.Attribute() as dest], value=value):
            base: ast.expr = dest
            while isinstance(base, ast.Attribute) and base.attr != table:
                base = base.value
            return (
                isinstance(base, ast.Name)
                and base.id == job
                and not any(isinstance(n, ast.Name) and n.id == job for n in ast.walk(value))
            )
    return False


def _copy(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Name)
        and call.func.id == "dict"
        and len(call.args) == 1
        and not call.keywords
    )


def _initializer(parts: list[CodeUnit]) -> ast.FunctionDef | None:
    """Only one concrete initializer can follow any overloads in the same module."""
    if len({u.path for u in parts}) != 1 or sum(len(u.body) for u in parts) > 4 * MAX_BODY_CHARS:
        return None
    groups: list[list[CodeUnit]] = []
    for u in sorted(parts, key=lambda unit: unit.start_line):
        if u.body.startswith(continuation_prefixes()):
            if not groups or groups[-1][0].symbol != u.symbol:
                return None
            groups[-1].append(u)
        else:
            if groups and groups[-1][-1].end_line >= u.start_line:
                return None
            groups.append([u])
    for i, (part, *rest) in enumerate(groups):
        if not (source := adjacent_source(part, rest)):
            return None
        fn = python_function(source)
        if not isinstance(fn, ast.FunctionDef) or not fn.col_offset or fn.name != "__init__":
            return None
        if i == len(groups) - 1:
            return None if fn.decorator_list else fn
        if len(fn.decorator_list) != 1 or not _overload(fn, {"__init__"}):
            return None
    return None


def _constructors(units: list[CodeUnit], name: str) -> list[CodeUnit] | None:
    """An outline without a local initializer can inherit one that replaces the table."""
    owners = [
        u
        for u in units
        if unnumbered(u.symbol).partition("::")[2] in {name, f"{name}::__init__"}
        and production_source(u, methods=True)
        and not is_generated_file(u.path)
    ]
    if not owners:
        return None
    if len({u.path for u in owners}) != 1:
        return []
    return [u for u in owners if u.symbol.count("::") == 2]


def _base_initializers(
    units: list[CodeUnit], owner: CodeUnit | ast.ClassDef
) -> list[CodeUnit] | None:
    """An ambiguous base forbids forwarding. Absent source leaves only the call's arguments."""
    if isinstance(owner, CodeUnit):
        parent = _base([owner, *units], owner.symbol.rpartition("::")[0])
        if not parent:
            return []
        if not parent[0]:
            return None
        name = bare_name(parent[0])
    else:
        match owner.bases:
            case []:
                return None
            case [ast.Name(id=name)]:
                pass
            case _:
                return []
    return _constructors(units, name)


def _bound_fields(
    fn: ast.FunctionDef, args: list[ast.expr], keywords: list[ast.keyword]
) -> dict[str, str]:
    """A partial can leave later slots open."""
    params = (fn.args.posonlyargs + fn.args.args)[1:]
    if len(args) > len(params) or any(isinstance(a, ast.Starred) for a in args):
        return {}
    bound = {p.arg: value for p, value in zip(params, args, strict=False)}
    named = {p.arg for p in (*fn.args.args, *fn.args.kwonlyargs)}
    for k in keywords:
        if not k.arg or k.arg in bound or (k.arg not in named and not fn.args.kwarg):
            return {}
        if k.arg in named:
            bound[k.arg] = k.value
    return {key: value.id for key, value in bound.items() if isinstance(value, ast.Name)}


def _constructor_bindings(
    units: list[CodeUnit], call: ast.Call, table: str
) -> dict[str, str] | None:
    """Bind names to the visible initializer and any fields it forwards to a base."""
    match call.func:
        case ast.Name(id=name) | ast.Attribute(attr=name):
            pass
        case _:
            return None
    args = call.args
    if name == "partial":
        match args:
            case [ast.Name(id=name) | ast.Attribute(attr=name), *args]:
                pass
            case _:
                return {}
    constructors = _constructors(units, name)
    if constructors is None:
        return None
    if not (fn := _initializer(constructors)):
        return {}
    source, forwarded = _method_sources(fn, bases=_base_initializers(units, constructors[0]))
    if table not in forwarded or _mutated(source, table):
        return {}
    bound = _bound_fields(fn, args, call.keywords)
    return {key: value for key, value in bound.items() if key in forwarded}


def _copy_slot(
    units: list[CodeUnit], factory: ast.FunctionDef, call: ast.Call, target: str, table: str
) -> bool:
    """Match a copied map to its declared positional slot, ignoring partial's callable."""
    if call.keywords or not isinstance(call.func, ast.Name):
        return False
    name = call.func.id
    args = [n.id for n in call.args if isinstance(n, ast.Name)]
    if len(args) != len(call.args) or args.count(target) != 1:
        return False
    if name == "partial":
        name = args.pop(0)
    if name == target or any(a != target and a.rsplit("_", 1)[-1] in _TABLE_ROLES for a in args):
        return False
    if (bindings := _constructor_bindings(units, call, table)) is not None:
        return bindings.get(table) == target
    params = factory.args.posonlyargs + factory.args.args
    slot = args.index(target)
    return args == [target] or (slot < len(params) and params[slot].arg == table)


def _handoff(
    units: list[CodeUnit],
    factory: ast.FunctionDef,
    stmt: ast.Assign | ast.Return,
    call: ast.Call,
    table: str,
) -> set[str] | None:
    """Follow the table into the returned object, directly or through a returned closure."""
    fn = factory
    if stmt not in factory.body:
        match factory.body[-2:]:
            case [
                ast.FunctionDef(decorator_list=[]) as inner,
                ast.Return(value=ast.Name(id=name)),
            ] if name == inner.name and stmt in inner.body:
                fn = inner
            case _:
                return None
    scope = _binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    if any(
        isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n is not fn.body[-1]
        for n in scope
    ):
        return None
    if isinstance(stmt, ast.Return):
        if stmt is not fn.body[-1]:
            return None
    else:
        match stmt.targets:
            case [ast.Name(id=target)]:
                pass
            case _:
                return None
        tail = fn.body[fn.body.index(stmt) + 1 :]
        match tail:
            case [ast.Return(value=ast.Call() as invoke)] if _copy(call) and _copy_slot(
                units, factory, invoke, target, table
            ):
                return set()
            case [*updates, ast.Return(value=ast.Name(id=result))] if target == result:
                if not all(_field_write(s, target, table) for s in updates):
                    return None
            case _:
                return None
    supplied = _passed(fn, call) if fn is not factory else set()
    if (bindings := _constructor_bindings(units, call, table)) is None:
        return supplied
    if bindings.get(table) != table:
        return None
    return {key for key in supplied if bindings.get(key) == key}


def _factory_nodes(units: list[CodeUnit], factory: ast.FunctionDef, table: str) -> _Factory | None:
    """Require one direct handoff, with no alias or replacement before the job is built."""
    if table not in {a.arg for a in (*factory.args.args, *factory.args.kwonlyargs)}:
        return None
    nodes: list[ast.AST] = list(factory.body)
    methods: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    fields: dict[ast.stmt, ast.ClassDef] = {}
    for node in nodes:
        if isinstance(node, ast.ClassDef):
            # Method locals do not rebind the factory parameter, but writes still matter.
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.append(member)
                else:
                    fields[member] = node
                    nodes.append(member)
        else:
            nodes.extend(ast.iter_child_nodes(node))
    refs = [n for n in nodes if isinstance(n, ast.Name) and n.id == table]
    counts = binding_counts(nodes)
    if (
        len(refs) != 1
        or counts[table]
        or any(
            isinstance(n, ast.keyword) and n.arg == table and n.value is not refs[0] for n in nodes
        )
    ):
        return None
    for stmt in nodes:
        if not isinstance(stmt, (ast.Return, ast.Assign)) or not isinstance(stmt.value, ast.Call):
            continue
        call = stmt.value
        if refs[0] not in call.args and not any(k.arg == table for k in call.keywords):
            continue
        if isinstance(call.func, ast.Name) and call.func.id == "dict" and call.keywords:
            return None
        if any(k.arg is None for k in call.keywords) or _mutated(
            [n for n in nodes if n is not call and n is not stmt], table
        ):
            return None
        field = ""
        if isinstance(stmt, ast.Assign):
            match stmt.targets:
                case [ast.Name(id=target)] if counts[target] == 1:
                    if stmt in fields:
                        field = target
                        if _mutated(nodes, field):
                            return None
                case _:
                    return None
        constructor = None
        forwarded: set[str] | None
        if owner := fields.get(stmt):
            match factory.body[-1]:
                case ast.Return(value=ast.Name(id=name)) if name == owner.name and _copy(call):
                    initializers = [m for m in methods if m.name == "__init__" and m in owner.body]
                    constructor = initializers[0] if len(initializers) == 1 else None
                    forwarded = set() if initializers else _generated_fields(owner)
                case _:
                    return None
        else:
            forwarded = _handoff(units, factory, stmt, call, table)
            if forwarded is None:
                return None
        for method in methods:
            bases = _base_initializers(units, owner) if owner and method is constructor else None
            source, supplied = _method_sources(method, bases=bases, class_field=field)
            nodes.extend(source)
            if field and _mutated(source, field):
                return None
            if method is constructor:
                forwarded = supplied
        return _Factory(nodes, table, field, forwarded)
    return None


def _copy_source(expr: ast.expr) -> ast.expr:
    """Only unmodified copies retain the entries of the original mapping."""
    if isinstance(expr, ast.Call):
        if _copy(expr):
            return expr.args[0]
        if (
            isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "copy"
            and not expr.args
            and not expr.keywords
        ):
            return expr.func.value
    return expr


def _table_aliases(nodes: list[ast.AST], target: str) -> set[ast.Name]:
    return {
        name
        for n in nodes
        if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
        and n.value is not None
        and isinstance(source := _copy_source(n.value), ast.Attribute)
        and source.attr == target
        for name in (n.targets if isinstance(n, ast.Assign) else [n.target])
        if isinstance(name, ast.Name)
    }


def _mutated(nodes: list[ast.AST], target: str) -> bool:
    """Only the verified factory handoff may pass a table to an unknown callable."""
    if writes_attribute(nodes, {target}):
        return True
    aliases = _table_aliases(nodes, target)
    alias_names = {alias.id for alias in aliases}
    names = {target, *alias_names}

    def table(value: ast.expr) -> bool:
        obj = _copy_source(value)
        return (
            isinstance(obj, ast.Name)
            and obj.id in names
            or isinstance(obj, ast.Attribute)
            and obj.attr == target
        )

    for node in nodes:
        match node:
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()) if name in alias_names:
                if node not in aliases:
                    return True
            case ast.Assign() | ast.AnnAssign() | ast.NamedExpr():
                if node.value is not None and table(node.value):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(t not in aliases for t in targets):
                        return True
            case ast.AugAssign() if table(node.target):
                return True
            case ast.Subscript(value=obj):
                if table(obj) and not isinstance(node.ctx, ast.Load):
                    return True
            case ast.Attribute(value=obj, attr=attr):
                if table(obj) and attr not in {
                    "copy",
                    "get",
                    "items",
                    "keys",
                    "values",
                    "__getitem__",
                }:
                    return True
            case ast.Call():
                if not _copy(node) and (
                    any(map(table, node.args)) or any(table(k.value) for k in node.keywords)
                ):
                    return True
            case ast.Compare():
                continue
            case ast.expr() | ast.Return():
                # A merge, conditional selection or escape can change the eventual dispatch.
                if any(table(n) for n in ast.iter_child_nodes(node) if isinstance(n, ast.expr)):
                    return True
    return False


def _method_sources(
    method: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    bases: list[CodeUnit] | None = None,
    class_field: str = "",
) -> tuple[list[ast.AST], set[str]]:
    """An unchanged constructor argument or a field copied from the receiver keeps its value."""
    nodes = list(ast.walk(method))
    args = method.args.posonlyargs + method.args.args
    supplied: set[str] = set()
    if not args:
        return nodes, supplied
    receiver = args[0].arg
    params = {a.arg for a in (*args[1:], *method.args.kwonlyargs)}
    counts = binding_counts(nodes)
    forwarded: set[ast.AST] = set()
    inherited: list[ast.AST] = []
    for node in nodes:
        match node:
            case ast.Assign(
                value=ast.Call(func=ast.Name(id="getattr") as getter, args=[_, key, *_])
            ):
                # Reading a field into a copy is distinct from invoking a computed setter.
                if not isinstance(key, ast.Constant) or not str(key.value).startswith("__"):
                    forwarded.add(getter)
            case ast.keyword(
                arg=option, value=ast.Attribute(value=ast.Name(id=owner), attr=field)
            ) if owner == receiver and option == field and counts[receiver] == 1:
                forwarded.add(node)
            case ast.Expr(
                value=ast.Call(
                    func=ast.Attribute(
                        value=ast.Call(func=ast.Name(id="super"), args=[], keywords=[]),
                        attr="__init__",
                    )
                ) as call
            ) if isinstance(method, ast.FunctionDef) and node in method.body:
                forwarded.add(call)
                supplied = _passed(method, call, bound=True)
                if bases is not None:
                    if base := _initializer(bases):
                        inherited, stored = _method_sources(base, bases=[], class_field=class_field)
                        bound = _bound_fields(base, call.args, call.keywords)
                        supplied = {k for k in supplied & stored if bound.get(k) == k}
                    else:
                        supplied.clear()
                elif len(call.args) >= len(args):
                    supplied.clear()
            case ast.Assign(
                targets=[ast.Attribute(value=ast.Name(id=obj), attr=field) as dest], value=value
            ) if counts[receiver] == 1:
                if (
                    method.name == "__init__"
                    and obj == receiver
                    # An instance field shadows the registered class table.
                    and field != class_field
                    and field in params
                    and isinstance(value, ast.Name)
                    and value.id == field
                    and counts[field] == 1
                    and node in method.body
                ):
                    supplied.add(field)
                    forwarded.update((node, dest))
                elif (
                    isinstance(value, ast.Attribute)
                    and value.attr == field
                    and isinstance(value.value, ast.Name)
                    and value.value.id == receiver
                ):
                    forwarded.add(dest)
    if method.decorator_list or isinstance(method, ast.AsyncFunctionDef):
        supplied.clear()
    return [n for n in nodes if n not in forwarded] + inherited, supplied


def _identity_decorator(fn: ast.FunctionDef, call: ast.Call, field: str) -> bool:
    """Only a local registration decorator that returns its original class is transparent."""
    if fn.decorator_list or _arguments(fn, call, bound=False) is None:
        return False
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    match body:
        case [ast.FunctionDef() as inner, ast.Return(value=ast.Name(id=name))] if (
            inner.name == name
        ):
            return _returns_class(inner, field) and not _mutated(list(ast.walk(inner)), field)
    return False


@dataclass(frozen=True, slots=True)
class _HandlerImport:
    alias: str
    module: str
    names: set[str]

    def matches(self, tree: ast.Module, bindings: list[ast.AST], before: int) -> bool:
        package, _, member = self.module.rpartition(".")
        return (
            binding_counts(n for n in bindings if not isinstance(n, ast.arg))[self.alias] == 1
            and not writes_attribute(bindings, self.names)
            and any(
                item.name == member
                and (item.asname or item.name) == self.alias
                and item.lineno < before
                for item in _package_imports(tree, package)
            )
        )


def _decorator_proof(
    units: list[CodeUnit],
    registration: CodeUnit,
    factory: ast.FunctionDef,
    field: str,
    name: str,
    call: ast.Call,
    handlers: _HandlerImport,
    generator: str = "",
) -> bool | public_import.RankedSources:
    path = registration.path
    module = module_scope(path)
    symbol = f"{module}::{name}"
    hits = [u for u in units if u.path == path and unnumbered(u.symbol) == symbol]
    statements = _statements(units, path, {name}, registration)
    if statements is None or any(binding_counts(_binding_nodes(t))[name] for _, t in statements):
        return False
    if hits:
        return (
            len(hits) == 1
            and hits[0].symbol == symbol
            and hits[0].end_line < registration.start_line
            and (fn := plain_function(hits[0], [])) is not None
            and _identity_decorator(fn, call, field)
        )

    # The head can change after retrieval. Match both the assignment and every factory piece.
    pieces = [
        u.model_copy(update={"body": "".join(source_lines(u))})
        for u in units
        if u.path == path and (u is registration or u.symbol == f"{module}::{factory.name}")
    ]

    def match(texts: dict[str, str]) -> str | None:
        text = texts[path]
        if not public_import._matches_lines(pieces, text, text.count("\n") + 1):
            return None
        if not (parsed := public_import._module(text, path)):
            return None
        tree, scope, bindings = parsed
        children = _child_scopes(scope)
        if (
            not {factory.name, name} <= _definitions(bindings, scope, children)
            or {handlers.alias, generator} & _global_rebindings(children)
            or (generator and not _generator_import([tree], generator))
            or not handlers.matches(tree, bindings, registration.start_line)
        ):
            return None
        # Exact lines can survive inside another scope or alongside a later replacement.
        declaration = next((n for n in tree.body if n.lineno == registration.start_line), None)
        if not isinstance(declaration, ast.Assign) or not isinstance(
            declaration.targets[0], ast.Name
        ):
            return None
        if binding_counts(bindings)[declaration.targets[0].id] != 1 or _mutated(bindings, field):
            return None
        for stmt in tree.body:
            if (
                isinstance(stmt, ast.FunctionDef)
                and stmt.name == name
                and stmt.lineno < registration.start_line
            ):
                return path if _identity_decorator(stmt, call, field) else None
        return None

    return public_import.RankedSources(set(), {path}, set(), match)


def _generator_intact(units: list[CodeUnit], registration: CodeUnit, name: str) -> bool:
    """A local decorator can replace a class even if it shares a generated initializer's name."""
    path = registration.path
    symbol = f"{module_scope(path)}::{name}"
    if any(u.path == path and unnumbered(u.symbol) == symbol for u in units):
        return False
    pieces = _statements(units, path, {name}, registration)
    if pieces is None:
        return False
    return _generator_import([tree for _, tree in pieces], name)


def _generator_import(trees: list[ast.Module], name: str) -> bool:
    bindings = [n for tree in trees for n in _binding_nodes(tree) if not isinstance(n, ast.arg)]
    expected = 0
    for tree in trees:
        for stmt in tree.body:
            match stmt:
                case ast.ImportFrom(level=0, module=module, names=names) if (
                    name == "define" and module in {"attrs", "attr"}
                ) or (name == "dataclass" and module == "dataclasses"):
                    pass
                case ast.Import(names=names) if name in {"attrs", "dataclasses"}:
                    pass
                case _:
                    continue
            expected += sum(a.name == name and a.asname in (None, name) for a in names)
    return binding_counts(bindings)[name] == expected <= 1


def _result_proof(
    units: list[CodeUnit],
    registration: CodeUnit,
    factory: ast.FunctionDef,
    field: str,
    handlers: _HandlerImport,
) -> bool | public_import.RankedSources:
    """Require one outer return and one binding of its result, excluding nested returns."""
    scope = _binding_nodes(ast.Module(body=factory.body, type_ignores=[]))
    last = factory.body[-1]
    if not isinstance(last, ast.Return) or any(
        isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and n is not last for n in scope
    ):
        return False
    if not isinstance(last.value, ast.Name):
        return True
    result = last.value.id
    counts = binding_counts(n for n in scope if not isinstance(n, ast.arg))
    counts.update(a.arg for a in ast.iter_child_nodes(factory.args) if isinstance(a, ast.arg))
    classes = [n for n in factory.body if isinstance(n, ast.ClassDef) and n.name == result]
    generator = ""
    if len(classes) == 1 and classes[0].decorator_list:
        match classes[0].decorator_list:
            case [applied]:
                fn = applied.func if isinstance(applied, ast.Call) else applied
            case _:
                return False
        match fn:
            case ast.Name(id="define" | "dataclass"):
                generator = fn.id
            case ast.Attribute(value=ast.Name(id=module), attr=member) if (module, member) in {
                ("dataclasses", "dataclass"),
                ("attrs", "define"),
            }:
                generator = module
            case ast.Name(id=wrapper) if (
                isinstance(applied, ast.Call) and counts[result] == 1 and not counts[wrapper]
            ):
                return _decorator_proof(
                    units, registration, factory, field, wrapper, applied, handlers
                )
            case _:
                return False
        if counts[generator] or not _generator_intact(units, registration, generator):
            return False
    if counts[result] == 1:
        return True
    if counts[result] != 2 or len(classes) != 1:
        return False
    for stmt in scope:
        match stmt:
            case ast.Assign(
                targets=[ast.Name(id=target)],
                value=ast.Call(
                    func=ast.Call(func=ast.Name(id=decorator)) as call,
                    args=[ast.Name(id=source)],
                    keywords=[],
                ),
            ) if target == source == result and not counts[decorator]:
                return _decorator_proof(
                    units, registration, factory, field, decorator, call, handlers, generator
                )
    return False


def _registration(
    units: list[CodeUnit], name: str
) -> tuple[CodeUnit, ast.Dict, _Factory, ast.FunctionDef] | None:
    package = units[0].path.removeprefix("src/").partition("/")[0]
    assignment = re.compile(rf"(?m)^{re.escape(name)}\s*(?:[:=]|[|+]=)")
    candidates = []
    for u in units:
        if not u.path.endswith(".py") or not u.path.removeprefix("src/").startswith(package + "/"):
            continue
        if bare_name(unnumbered(u.symbol)) == name and production_source(u):
            return None
        if u.symbol or name not in u.body or not _source_mention(u.path):
            continue
        if len(u.body) > MAX_BODY_CHARS or assignment.search(u.body):
            candidates.append(u)
    if len(candidates) != 1:
        return None
    unit = candidates[0]
    if is_generated_file(unit.path) or not source_lines(unit):
        return None
    try:
        body = ast.parse(unit.body).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    match body:
        case [
            ast.Assign(
                targets=[ast.Name(id=target)],
                value=ast.Call(func=ast.Name(id=builder), args=args, keywords=options),
            )
        ] if target == name:
            if (
                all(isinstance(arg, ast.Constant) for arg in args)
                and (table := _handler_table(options))
                and (factory := _factory_source(units, unit, builder))
                and (checked := _factory_nodes(units, factory, table[0]))
                and _published_table_intact(units, unit, checked.field)
            ):
                return unit, table[1], checked, factory
    return None


def _statements(
    units: list[CodeUnit], path: str, names: set[str], skip: CodeUnit | None = None
) -> list[tuple[CodeUnit, ast.Module]] | None:
    """Bound the work even if every snippet mentions a candidate binding."""
    remaining = 4 * MAX_BODY_CHARS
    pieces = []
    for u in units:
        if u.path != path or u is skip or (u.symbol and u.kind not in {"other", "file_header"}):
            continue
        if not ("*" in u.body and "import" in u.body) and not any(name in u.body for name in names):
            continue
        remaining -= len(u.body)
        if remaining < 0 or _wildcard(u) or not source_lines(u):
            return None
        try:
            pieces.append((u, ast.parse(u.body)))
        except (SyntaxError, ValueError, RecursionError):
            return None
    return pieces


def _published_table_intact(units: list[CodeUnit], registration: CodeUnit, field: str) -> bool:
    """A later module statement can update the class table through a separate alias."""
    if not field:
        return True
    directory = registration.path.rpartition("/")[0]
    for path in {registration.path, f"{directory}/__init__.py"}:
        pieces = _statements(units, path, {field}, registration)
        if pieces is None:
            return False
        nodes = [n for _, tree in pieces for n in _binding_nodes(tree)]
        if aliases := _table_aliases(nodes, field):
            pieces = _statements(units, path, {a.id for a in aliases}, registration)
            if pieces is None:
                return False
            nodes.extend(n for _, tree in pieces for n in _binding_nodes(tree))
        if _mutated(nodes, field):
            return False
    return True


def _package_imports(tree: ast.Module, package: str, child: str = "") -> list[ast.alias]:
    suffix = "." + child if child else ""
    sources = {"." + child, package + suffix, package.removeprefix("src.") + suffix}
    return [
        item
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom) and "." * stmt.level + (stmt.module or "") in sources
        for item in stmt.names
    ]


def _exports_match(
    units: list[CodeUnit],
    source: CodeUnit,
    symbol: str,
    names: set[str],
    *,
    alias: str = "",
    imported: str = "",
) -> bool:
    """An initializer can replace a named class, a factory result or a handler module."""
    path = source.path
    package, _, owner = module_scope(path).rpartition(".")
    directory = path.rpartition("/")[0]
    init = f"{directory}/__init__.py"
    bindings = {symbol: owner}
    if imported:
        bindings[imported] = ""
    competing = {f"{directory}/{child or name}/__init__.py" for name, child in bindings.items()}
    shadows = {(init, name) for name in bindings}
    if alias:
        shadows.add((path, alias))
    for u in units:
        if u.path in competing:
            return False
        if u is source or u.path not in (path, init):
            continue
        scope = unnumbered(u.symbol)
        if scope.count("::") == 1 and (u.path, bare_name(scope)) in shadows:
            return False
    protected = names | set(bindings)
    pieces = _statements(units, init, protected, source)
    if pieces is None:
        return False
    for _, tree in pieces:
        if writes_attribute(ast.walk(tree), protected):
            return False
        counts = binding_counts(_binding_nodes(tree))
        # Only a direct re-export from the defining module preserves the binding.
        for name, child in bindings.items():
            direct = sum(
                1
                for item in _package_imports(tree, package, child)
                if item.name == name and item.asname in (None, name)
            )
            if counts[name] != direct:
                return False
    return True


def _imported(
    units: list[CodeUnit], registration: CodeUnit, registry: str, alias: str, names: set[str]
) -> str:
    """Require a single earlier import from the package containing the registration."""
    package = module_scope(registration.path).rpartition(".")[0]
    imported = ""
    pieces = _statements(units, registration.path, {registry, alias, *names}, registration)
    if not pieces:
        return ""
    for u, tree in pieces:
        counts = binding_counts(ast.walk(tree))
        if counts[registry] or writes_attribute(ast.walk(tree), names):
            return ""
        if not counts[alias]:
            continue
        if counts[alias] != 1 or imported or u.end_line >= registration.start_line:
            return ""
        for item in _package_imports(tree, package):
            if (item.asname or item.name) == alias:
                imported = item.name
        if not imported:
            return ""
    if (
        not imported
        or imported == registry
        or not _exports_match(units, registration, registry, names, alias=alias, imported=imported)
    ):
        return ""
    return f"{package}.{imported}"


@dataclass(frozen=True, slots=True)
class _Dispatch:
    scope: str
    name: str
    owns_job: bool = True


def _dispatch_receiver(
    nodes: list[ast.AST],
    receiver: str,
    field: str,
    keys: set[str],
    choices: set[ast.BoolOp],
    module: str,
    pending: set[_Dispatch],
) -> bool | None:
    """An indexed call must use the registered map. Only the original job owns the callback."""
    counts = binding_counts(nodes)
    aliases = {
        name.id: node.value
        for node in nodes
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and node.value is not None
        for name in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(name, ast.Name)
    }

    def resolve(value: ast.expr) -> ast.expr | None:
        while isinstance(value, ast.Name) and value.id in aliases:
            source = aliases[value.id]
            if counts[value.id] != 1 or (source.lineno, source.col_offset) >= (
                value.lineno,
                value.col_offset,
            ):
                return None
            value = source
        return value

    def original(value: ast.expr) -> bool:
        obj = resolve(value)
        return isinstance(obj, ast.Name) and obj.id == receiver

    same_job = True
    for call in nodes:
        if not isinstance(call, ast.Call):
            continue
        match resolve(call.func):
            case None | ast.BoolOp() | ast.IfExp():
                return None
            case ast.Name(id=name) if not counts[name]:
                job = bool(call.args and original(call.args[0]))
                pending.add(_Dispatch(module, name, job))
                continue
            case ast.Attribute(value=obj, attr=name) if original(obj):
                pending.add(_Dispatch("", name))
                continue
            case ast.Subscript(value=mapping, slice=key):
                pass
            case ast.Call(func=lookup, args=[key, *_]) if isinstance(
                method := resolve(lookup), ast.Attribute
            ) and method.attr in {"get", "__getitem__"}:
                mapping = method.value
            case _:
                continue
        table = resolve(mapping)
        source = _copy_source(table) if table is not None else None
        if source not in choices and not (
            isinstance(source, ast.Attribute) and source.attr == field and original(source.value)
        ):
            return None
        index = resolve(key)
        if not isinstance(index, ast.Constant) or index.value not in keys:
            return None
        if not call.args or not original(call.args[0]):
            same_job = False
    return same_job


def _entry_nodes(
    fn: ast.FunctionDef,
    table: str,
    keys: set[str],
    module: str,
    owns_job: bool,
    pending: set[_Dispatch],
) -> tuple[list[ast.AST], bool] | None:
    """Only a job passed through to the first parameter can own the registered table."""
    nodes = list(ast.walk(fn))
    params = fn.args.posonlyargs + fn.args.args
    counts = binding_counts(nodes)
    if owns_job and (not params or counts[params[0].arg] != 1):
        return None
    receiver = params[0].arg if owns_job else ""
    defaults = zip(reversed(params), reversed(fn.args.defaults), strict=False)
    optional = {
        p.arg
        for p, default in defaults
        if isinstance(default, ast.Constant)
        and default.value is None
        and p.arg.rsplit("_", 1)[-1] in _TABLE_ROLES
        and counts[p.arg] == 1
    }
    choices = set()
    for node in nodes:
        match node:
            case ast.Subscript(
                value=ast.BoolOp(
                    op=ast.Or(),
                    values=[ast.Name(id=name), ast.Attribute(value=ast.Name(id=owner), attr=field)],
                ) as choice,
                ctx=ast.Load(),
            ) if name == field == table and name in optional and owner == receiver:
                choices.add(choice)
    same_job = _dispatch_receiver(nodes, receiver, table, keys, choices, module, pending)
    if same_job is None:
        return None
    return [node for node in nodes if node not in choices], same_job


@dataclass(slots=True)
class _DispatchSources:
    definitions: dict[tuple[str, str], list[ast.FunctionDef | ast.AsyncFunctionDef | None]]
    delegates: dict[str, list[CodeUnit]]
    nodes: list[ast.AST]
    complete: bool
    remaining: int


def _neighbors(
    units: list[CodeUnit],
    entry: CodeUnit,
    module: str,
    factory_module: str,
    class_field: str,
) -> _DispatchSources | None:
    """Read helpers beside the factory only when reached from its methods."""
    owner = entry.symbol.rpartition("::")[0]
    scopes = {module, owner, owner.partition("::")[0]}
    groups: dict[tuple[str, str], list[CodeUnit]] = {}
    sources = _DispatchSources({}, {}, [], True, 4 * MAX_BODY_CHARS)
    for unit in units:
        if unit.kind != "function" or unit.symbol == entry.symbol:
            continue
        prefix, _, name = unnumbered(unit.symbol).rpartition("::")
        if prefix in scopes:
            groups.setdefault((unit.path, unit.symbol), []).append(unit)
        elif prefix == factory_module:
            sources.delegates.setdefault(name, []).append(unit)
    # A missing piece rules out the callback. Other bodies can still show a table write.
    for part, *rest in groups.values():
        prefix, _, name = unnumbered(part.symbol).rpartition("::")
        size = len(part.body) + sum(len(u.body) for u in rest)
        fn = None
        if size <= sources.remaining:
            sources.remaining -= size
            if source := adjacent_source(part, rest):
                fn = python_function(source)
                if fn and fn.name != name:
                    fn = None
        if prefix == owner and class_field and name == "__init__" and not fn:
            return None
        key = ("" if prefix == owner else prefix, name)
        sources.definitions.setdefault(key, []).append(fn)
        if not fn:
            sources.complete = False
            continue
        if fn.name == "__init__":
            sources.nodes.extend(
                _method_sources(fn, bases=_base_initializers(units, part), class_field=class_field)[
                    0
                ]
            )
        else:
            sources.nodes.extend(ast.walk(fn))
    return sources


def _callback_sources(
    units: list[CodeUnit],
    hidden: list[CodeUnit],
    entry: CodeUnit,
    module: str,
    factory: _Factory,
    keys: set[str],
    handlers: set[str],
    factory_module: str,
) -> tuple[list[ast.AST] | None, bool]:
    """Public helpers and receiver methods can change a callback without ranking for a slot."""
    if not (sources := _neighbors(units, entry, module, factory_module, factory.class_field)):
        return None, False
    first = plain_function(entry, hidden)
    complete = first is not None and sources.complete
    entry_module = entry.symbol.partition("::")[0]
    # The ranked entry can be a protocol whose implementation lives inside the factory.
    definitions = sources.definitions
    local: set[ast.AST] = set()
    for n in factory.nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.setdefault(("", n.name), []).append(n)
            local.add(n)
    if first:
        definitions.setdefault(("", first.name), []).append(first)
    elif not _source_intact(entry, hidden, factory.field):
        return None, False
    # A helper can be reached with both the original job and a child. Check each case once.
    pending = {_Dispatch(module, name) for name in handlers}
    pending.add(_Dispatch("", bare_name(entry.symbol)))
    seen: set[_Dispatch] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        key = (current.scope, current.name)
        if current.scope == factory_module and (pieces := sources.delegates.pop(current.name, [])):
            sources.remaining -= sum(len(p.body) for p in pieces)
            if sources.remaining < 0 or not (helper := plain_function(pieces[0], pieces[1:])):
                return None, False
            definitions[key] = [helper]
            sources.nodes.extend(ast.walk(helper))
        matches = definitions.get(key, [])
        if current.scope and len(matches) > 1:
            return None, False
        for method in matches:
            if not isinstance(method, ast.FunctionDef) or method.decorator_list:
                return None, False
            origin = factory_module if method in local else current.scope or entry_module
            calls: set[_Dispatch] = set()
            checked = _entry_nodes(method, factory.field, keys, origin, current.owns_job, calls)
            if not checked:
                return None, False
            # Only the entry and its delegates identify the implementing class. Handlers
            # can call unrelated services on their first argument.
            pending.update(c for c in calls if c.scope or current.scope != module)
            body, same_job = checked
            complete = complete and same_job
            if method is first:
                sources.nodes.extend(body)
    return sources.nodes, complete


def _rebound(query: str, module: str, name: str) -> bool:
    return _owner_rebound(query, module.removeprefix("src."), name) and _owner_rebound(
        query, module, name
    )


def _callback(
    rows: list[CodeUnit],
    hidden: list[CodeUnit],
    query: str,
    local: str,
    call: ast.Call,
    option: str,
    sources: list[ast.AST],
) -> int | None:
    if not isinstance(call.func, ast.Attribute):
        return None
    protected = {option, call.func.attr}
    if (
        writes_attribute(sources, protected)
        or any(map(namespace_access, sources))
        or any(
            isinstance(n, ast.keyword)
            and n.arg == option
            and not (isinstance(n.value, ast.Name) and n.value.id == option)
            for n in sources
        )
    ):
        return None
    owners = re.findall(rf"\b(\w+)`? (?:called|named) `?{re.escape(local)}\b", query)
    if len(owners) != 1:
        return None
    owner = owners[0]
    for outline in rows[:_FIRST_PAGE]:
        if (
            outline.kind != "class_skeleton"
            or bare_name(outline.symbol) != owner
            or not production_source(outline)
            or is_generated_file(outline.path)
        ):
            continue
        module = outline.symbol.partition("::")[0]
        trial = [outline, *(u for u in rows if u is not outline)]
        methods = _methods(trial, outline.symbol)
        index = methods.get(call.func.attr)
        if (
            index is None
            or index >= _POOL_KEEP
            or _rebound(query, module, owner)
            or not _exports_match(rows + hidden, outline, owner, protected)
            or not _names_owner(trial, hidden, module, owner, query)
            or not isinstance(fn := _method(trial[index]), ast.FunctionDef)
            or _arguments(fn, call, bound=True) is None
        ):
            return None
        if (init := methods.get("__init__")) is not None:
            # An indexed constructor can carry an adjacent field's trailing comment.
            source = "".join(source_lines(trial[init]))
            prefix = trial[init].body.removesuffix(source)
            if (
                source
                and prefix
                and all(line.lstrip().startswith("#") for line in prefix.splitlines())
            ):
                trial[init] = trial[init].model_copy(update={"body": source})
        if _consistent(trial, hidden, (index,)):
            return next(i for i, u in enumerate(rows) if u.unit_id == trial[index].unit_id)
    return None


def _functions(rows: list[CodeUnit], hidden: list[CodeUnit], module: str) -> dict[str, int]:
    """Index unique top-level definitions, checking hidden hits for competing bindings."""
    units = rows + hidden
    path = module.replace(".", "/") + ".py"
    functions: dict[str, list[int]] = {}
    for i, hit in enumerate(units):
        parent, _, name = unnumbered(hit.symbol).rpartition("::")
        if parent == module:
            functions.setdefault(name, []).append(i)
    pieces = _statements(units, path, set(functions))
    if pieces is None:
        return {}
    rebound = binding_counts(n for _, tree in pieces for n in _binding_nodes(tree))
    return {
        name: indices[0]
        for name, indices in functions.items()
        if len(indices) == 1
        and indices[0] < min(len(rows), _POOL_KEEP)
        and not rebound[name]
        and rows[indices[0]].symbol == f"{module}::{name}"
        and rows[indices[0]].path == path
        and production_source(rows[indices[0]])
        and not is_generated_file(path)
    }


def _source_intact(entry: CodeUnit, hidden: list[CodeUnit], field: str) -> bool:
    """An unreadable neighbor must not hide writes in a selected function."""
    if fn := plain_function(entry, hidden):
        return not _mutated(list(ast.walk(fn)), field)
    return all(
        (part := plain_function(u, [])) is not None and not _mutated(list(ast.walk(part)), field)
        for u in [entry, *hidden]
        if u.path == entry.path and u.symbol == entry.symbol
    )


def _select(
    rows: list[CodeUnit],
    hidden: list[CodeUnit],
    query: str,
    setup: ast.Call,
    entry: CodeUnit,
    fixed: int,
) -> tuple[tuple[int, ...], public_import.RankedSources | None] | None:
    units = rows + hidden
    if not isinstance(setup.func, ast.Name) or not (
        registration := _registration(units, setup.func.id)
    ):
        return None
    unit, table, factory, definition = registration
    requested = _targets(setup.args[0], table)
    targets = dict.fromkeys(requested.values())
    aliases = {alias for alias, _ in targets}
    names = {name for _, name in targets}
    if len(aliases) != 1 or len(names) >= _FIRST_PAGE or writes_attribute(factory.nodes, names):
        return None
    if _rebound(query, module_scope(unit.path), setup.func.id):
        return None
    alias = aliases.pop()
    if not (module := _imported(units, unit, setup.func.id, alias, names)):
        return None
    proof = _result_proof(
        units, unit, definition, factory.field, _HandlerImport(alias, module, names)
    )
    if not proof:
        return None
    functions = _functions(rows, hidden, module)
    attempts = 0
    handlers = []
    helpers = []
    callbacks: list[tuple[str, ast.Call, str]] = []
    options = {
        k.arg: k.value.id
        for k in setup.keywords
        if isinstance(k.value, ast.Name) and k.arg in factory.forwarded
    }
    for _, name in targets:
        index = functions.get(name)
        if index is None or not (fn := plain_function(rows[index], hidden)):
            return None
        handlers.append(index)
        bound = binding_counts(ast.walk(fn))
        for node in _binding_nodes(ast.Module(body=fn.body, type_ignores=[])):
            if attempts >= _FIRST_PAGE:
                break
            if not isinstance(node, ast.Call):
                continue
            match node.func:
                case ast.Name(id=helper) if helper.startswith("_") and not bound[helper]:
                    if (candidate := functions.get(helper)) is None:
                        continue
                    attempts += 1
                    callee = plain_function(rows[candidate], hidden)
                    if callee and _arguments(callee, node, bound=False) is not None:
                        helpers.append(candidate)
                case ast.Attribute(value=ast.Attribute(value=ast.Name(id=obj), attr=option)) if (
                    option in options
                ):
                    attempts += 1
                    args = fn.args.posonlyargs + fn.args.args
                    if args and obj == args[0].arg and bound[obj] == 1:
                        callbacks.append((options[option], node, option))
    selected = [*handlers, *helpers]
    sources, complete = _callback_sources(
        units, hidden, entry, module, factory, set(requested), names, module_scope(unit.path)
    )
    if sources is None or _mutated(sources, factory.field):
        return None
    if not complete and not all(_source_intact(rows[i], hidden, factory.field) for i in selected):
        return None
    if callbacks and complete:
        sources.extend(factory.nodes)
        for local, call, field in callbacks:
            callback = _callback(rows, hidden, query, local, call, field, sources)
            # A pinned namesake can leave room for the handlers alone.
            if callback is not None and len({*range(fixed), *selected, callback}) <= _FIRST_PAGE:
                selected.append(callback)
    return tuple(dict.fromkeys(selected)), proof if isinstance(
        proof, public_import.RankedSources
    ) else None


async def place_factory_handlers(
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
    *,
    verify: Callable[[public_import.RankedSources], Awaitable[str | None]] | None = None,
) -> list[CodeUnit]:
    """Keep the named operation and its registered handlers together."""
    if not ranked or not ranked[0].path.endswith(".py") or "{" not in query or "=" not in query:
        return ranked
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    # A cursor can rebuild its pool from a whitespace-equivalent question.
    query = " ".join(query.split())
    budget = st.result.budget
    page = ranked[:_FIRST_PAGE]
    if (
        len(query) > 2048
        or not query.endswith("?")
        or "`" not in query
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or not st.definition_rows
        or any(r.get("ambiguous_scope") for r in st.definition_rows)
        or st.imported_id
        or st.supporting_ids
        or st.result.path_prefix
        or (budget is not None and not budget.left_ms())
        or ranked[0].kind != "function"
        or not production_source(ranked[0], methods=True)
        or not _eligible(st, ranked, query, fixed=_FIRST_PAGE)
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or not (example := _example(query, page, hidden))
        or (budget is not None and not budget.left_ms())
    ):
        return ranked
    # Preserve the direct calls, including a resolved class ahead of its callback.
    ids = {str(row["chunk_id"]) for row in st.definition_rows}
    words = set(re.findall(r"\b\w+\b", query))
    direct = tuple(
        i
        for i, u in enumerate(ranked[:SEARCH_MAX_RESULTS])
        if i == 0 or u.unit_id in ids or bare_name(unnumbered(u.symbol)) in words
    )
    initial = tuple(i for i in direct if i < _FIRST_PAGE)
    fixed = initial[-1] + 1
    selection = _select(ranked, hidden, query, *example, fixed)
    if not selection or (budget is not None and not budget.left_ms()):
        return ranked
    selected, proof = selection
    # A cursor can ask for a longer page. A larger helper may then leave no space for a
    # second directly requested implementation, even when its slot is unchanged.
    reserved = tuple(i for i in direct if i >= _FIRST_PAGE and i not in selected)
    inline = set(re.findall(r"\b\w+\b", " ".join(query.split("`")[1::2])))
    if any(
        ranked[i].unit_id in ids or bare_name(unnumbered(ranked[i].symbol)) in inline
        for i in reserved
    ):
        return ranked
    group = tuple(dict.fromkeys((*initial, *selected)))
    if not group_subject(query, page, tuple(ranked[i].unit_id for i in group)):
        return ranked
    if proof:
        if not verify or not _order(ranked, selected, query, fixed, reserved=reserved):
            return ranked
        # The verifier can spend half the time left and reserves a final statement.
        if (
            budget and not budget.allows(int(2 * STATEMENT_FLOOR_S * 1000))
        ) or public_import._remaining_seconds(public_import._RANK_SECONDS) < STATEMENT_FLOOR_S:
            degradations.unkeepable()
            return ranked
        if (
            await verify(proof) not in proof.modules
            or st.result.partial
            or (budget and not budget.left_ms())
        ):
            return ranked
    # An earlier, costlier card can push the last direct body over a short page's budget.
    placed = _place(
        st, ranked, query, hidden, selected, priority=group, fixed=fixed, reserved=reserved
    )
    if placed is not ranked:
        st.direct_sources = ranked, frozenset(ranked[i].unit_id for i in direct)
    return placed

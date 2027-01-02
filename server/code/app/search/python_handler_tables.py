"""Verify how a Python factory stores, forwards and mutates a handler table."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass

from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import (
    is_generated_file,
)
from server.code.app.search.python_bindings import (
    binding_counts,
    writes_attribute,
)
from server.code.app.search.ranked_python import (
    adjacent_source,
    production_source,
)
from server.code.app.search.receiver_methods import (
    _base,
    _outline_class,
    _outline_source,
    _overload,
)
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.py_member_reads import (
    _binding_nodes,
)
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit

_TABLE_ROLES = {"handlers", "callbacks", "validators", "processors", "rules", "routes", "dispatch"}
_Bindings = dict[str, tuple[str, str]]
_ResolveImports = Callable[[str, list[ast.AST]], _Bindings | None]


@dataclass(frozen=True, slots=True)
class _Factory:
    nodes: list[ast.AST]
    parameter: str
    class_field: str
    forwarded: set[str]
    job: str
    constructor: ast.FunctionDef | ast.AsyncFunctionDef | None
    owner: ast.ClassDef | None
    item_readers: frozenset[str]

    @property
    def field(self) -> str:
        return self.class_field or self.parameter

    @property
    def uses_base_initializer(self) -> bool:
        if self.constructor:
            return any(
                isinstance(n, ast.Attribute) and n.attr == "__init__"
                for n in ast.walk(self.constructor)
            )
        return not (self.class_field and self.forwarded)

    @property
    def methods(self) -> list[ast.FunctionDef]:
        # A subclass hook can define a namesake for future subclasses.
        if not self.owner:
            return []
        return [m for m in self.owner.body if isinstance(m, ast.FunctionDef)]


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


def _post_init_changes(hook: ast.FunctionDef, mapping: str) -> bool:
    """An initialization hook can replace a field or change the mapping through an alias."""
    params = hook.args.posonlyargs + hook.args.args
    if not params or hook.decorator_list:
        return True
    receiver = params[0].arg
    nodes = list(ast.walk(hook))
    methods = {n.func for n in nodes if isinstance(n, ast.Call)}
    owners = {n.value for n in nodes if isinstance(n, ast.Attribute) and n not in methods}
    # Passing the whole job to another function exposes its input too.
    if any(isinstance(n, ast.Name) and n.id == receiver and n not in owners for n in nodes):
        return True
    # A hook can compute a local value from the input while initializing another field.
    reads = set()
    for stmt in nodes:
        match stmt:
            case ast.Assign(
                targets=[ast.Name()],
                value=ast.Call(
                    func=ast.Name() | ast.Attribute(),
                    args=[ast.Attribute(value=ast.Name(id=obj), attr=name)],
                    keywords=[],
                ) as call,
            ) if (
                obj == receiver
                and name == mapping
                and not (isinstance(call.func, ast.Attribute) and call.func.attr in vars(dict))
            ):
                reads.add(call)
    return _mutated([n for n in nodes if n not in reads], mapping)


def _field_flag(value: ast.expr | None, name: str, default: bool) -> bool | None:
    if isinstance(value, ast.Call):
        for option in value.keywords:
            if option.arg == name:
                flag = option.value
                return (
                    flag.value
                    if isinstance(flag, ast.Constant) and isinstance(flag.value, bool)
                    else None
                )
    return default


def _positional_field(cls: ast.ClassDef, fields: set[str]) -> str:
    """A keyword-only field can precede the field that accepts the example mapping."""
    if not fields or len(cls.decorator_list) != 1:
        return ""
    keyword = _field_flag(cls.decorator_list[0], "kw_only", False)
    if keyword is None:
        return ""
    name = _first_positional(cls, keyword)
    return name if name and name in fields else ""


def _first_positional(cls: ast.ClassDef, keyword: bool) -> str | None:
    """An empty string means no positional field. None means its identity is uncertain."""
    for stmt in cls.body:
        match stmt:
            case ast.AnnAssign(target=ast.Name(id=name), annotation=ann, value=value):
                annotation = _module_alias(ann.value if isinstance(ann, ast.Subscript) else ann)
                if annotation.rpartition(".")[2] == "ClassVar":
                    continue
                if annotation.rpartition(".")[2] == "KW_ONLY":
                    keyword = True
                    continue
            case ast.Assign(value=ast.Call(func=fn) as value) if (
                _module_alias(fn).rpartition(".")[2] == "field"
            ):
                # An unannotated field can participate in a generated initializer.
                name = ""
            case _:
                continue
        init = _field_flag(value, "init", True)
        named = _field_flag(value, "kw_only", keyword)
        if init is False or named is True:
            continue
        return name if name and init and named is False else None
    return ""


def _generated_fields(cls: ast.ClassDef) -> set[str] | None:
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
    fields: set[str] = set()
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
    if any(
        isinstance(hook, ast.FunctionDef)
        and hook.name in {"__post_init__", "__attrs_pre_init__", "__attrs_post_init__"}
        and _post_init_changes(hook, _positional_field(cls, fields))
        for hook in cls.body
    ):
        return None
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


def _constructors(units: list[CodeUnit], name: str, module: str = "") -> list[CodeUnit] | None:
    """An outline without a local initializer can inherit one that replaces the table."""
    owners = [
        u
        for u in units
        if unnumbered(u.symbol).partition("::")[2] in {name, f"{name}::__init__"}
        and (not module or u.symbol.partition("::")[0] == module)
        and production_source(u, methods=True)
        and not is_generated_file(u.path)
    ]
    if not owners:
        # A package can re-export a class whose initializer is visible in another module.
        if module and _constructors(units, name) is not None:
            return []
        return None
    if len({u.path for u in owners}) != 1:
        return []
    return [u for u in owners if u.symbol.count("::") == 2]


def _base_binding(owner: ast.ClassDef, imports: _Bindings) -> tuple[str, str]:
    match owner.bases:
        case [ast.Name(id=name)]:
            return imports.get(name, ("", name))
        case [ast.Attribute(value=obj, attr=name)]:
            binding = imports.get(_module_alias(obj))
            if binding and not binding[1]:
                return binding[0], name
    return "", ""


def _base_initializers(
    units: list[CodeUnit], owner: CodeUnit | ast.ClassDef, imports: _Bindings | None
) -> list[CodeUnit] | None:
    """An ambiguous base forbids forwarding. Absent source leaves only the call's arguments."""
    if isinstance(owner, CodeUnit):
        parent = _base([owner, *units], owner.symbol.rpartition("::")[0])
        if not parent:
            return []
        if not parent[0]:
            return None
        name = bare_name(parent[0])
        if imports is None:
            return []
        module, name = imports.get(name, ("", name))
    else:
        if not owner.bases:
            return None
        if imports is None:
            return []
        module, name = _base_binding(owner, imports)
    return _constructors(units, name, module) if name else []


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


def _module_alias(expr: ast.expr | None) -> str:
    fields = []
    while isinstance(expr, ast.Attribute):
        fields.append(expr.attr)
        expr = expr.value
    return ".".join([expr.id, *reversed(fields)]) if isinstance(expr, ast.Name) else ""


def _class_rebound(factory: ast.FunctionDef, target: ast.expr, *, base: bool) -> bool:
    """An imported class or any part of its qualified name can change inside the factory."""
    root, *attributes = _module_alias(target).split(".")
    if not root:
        return False
    if base:
        # A base expression runs before the class body and method locals exist.
        scope = _binding_nodes(ast.Module(body=factory.body, type_ignores=[]))
        nodes = [node for node in scope if not isinstance(node, ast.arg)]
        nodes.extend(ast.iter_child_nodes(factory.args))
    else:
        # A constructor can be called in a returned closure.
        nodes = list(ast.walk(factory))
    counts = binding_counts(n for n in nodes if not isinstance(n, ast.alias))
    return counts[root] > 0 or (bool(attributes) and writes_attribute(nodes, set(attributes)))


def _constructor_bindings(
    units: list[CodeUnit],
    factory: ast.FunctionDef,
    call: ast.Call,
    table: str,
    imports: _Bindings,
    resolve: _ResolveImports,
    *,
    mapping: str | None = None,
) -> tuple[dict[str, str] | None, str]:
    """Bind names to the visible initializer and any fields it forwards to a base."""
    target = call.func
    args = call.args
    if _module_alias(target).rpartition(".")[2] == "partial":
        if not args or not isinstance(args[0], (ast.Name, ast.Attribute)):
            return {}, ""
        target, *args = args
    match target:
        case ast.Name(id=local):
            module, name = imports.get(local, ("", local))
            if not name:
                return {}, ""
        case ast.Attribute(value=obj, attr=name):
            module, member = imports.get(_module_alias(obj), ("", ""))
            if member:
                return {}, ""
        case _:
            return None, ""
    if module and _class_rebound(factory, target, base=False):
        return {}, ""
    constructors = _constructors(units, name, module)
    if constructors is None:
        return None, ""
    if not (fn := _initializer(constructors)):
        return {}, ""
    owner = constructors[0].symbol.rpartition("::")[0]
    bases = _base_initializers(units, constructors[0], resolve(owner.partition("::")[0], []))
    if not (checked := _method_sources(fn, bases=bases)):
        return {}, ""
    source, forwarded = checked
    if table not in forwarded or _mutated(source, table):
        return {}, ""
    bound = _bound_fields(fn, args, call.keywords)
    params = fn.args.posonlyargs + fn.args.args
    # A same-name keyword can forward a later default instead of the example input.
    if mapping is not None and len(params) > 1 and params[1].arg not in {mapping, table}:
        bound.pop(params[1].arg, None)
    return {key: value for key, value in bound.items() if key in forwarded}, owner


def _copy_slot(
    units: list[CodeUnit],
    factory: ast.FunctionDef,
    call: ast.Call,
    target: str,
    table: str,
    imports: _Bindings,
    resolve: _ResolveImports,
) -> str | None:
    """Match a copied map to its declared positional slot, ignoring partial's callable."""
    if call.keywords or not (name := _module_alias(call.func)):
        return None
    values = call.args
    if name.rpartition(".")[2] == "partial":
        if not values or not (name := _module_alias(values[0])):
            return None
        values = values[1:]
    args = [n.id for n in values if isinstance(n, ast.Name)]
    if len(args) != len(values) or args.count(target) != 1:
        return None
    if name == target or any(a != target and a.rsplit("_", 1)[-1] in _TABLE_ROLES for a in args):
        return None
    bindings, owner = _constructor_bindings(units, factory, call, table, imports, resolve)
    if bindings is not None:
        return owner if bindings.get(table) == target else None
    params = factory.args.posonlyargs + factory.args.args
    slot = args.index(target)
    if args == [target] or (slot < len(params) and params[slot].arg == table):
        return owner
    return None


def _handoff(
    units: list[CodeUnit],
    factory: ast.FunctionDef,
    stmt: ast.Assign | ast.Return,
    call: ast.Call,
    table: str,
    imports: _Bindings,
    resolve: _ResolveImports,
) -> tuple[set[str], str] | None:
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
            case [ast.Return(value=ast.Call() as invoke)] if _copy(call):
                owner = _copy_slot(units, factory, invoke, target, table, imports, resolve)
                return (set(), owner) if owner is not None else None
            case [*updates, ast.Return(value=ast.Name(id=result))] if target == result:
                if not all(_field_write(s, target, table) for s in updates):
                    return None
            case _:
                return None
    supplied = _passed(fn, call) if fn is not factory else set()
    params = fn.args.posonlyargs + fn.args.args
    mapping = params[0].arg if params else ""
    # Check both the input before construction and the returned object's fields.
    if mapping in supplied and _mutated([n for n in ast.walk(fn) if n is not call], mapping):
        supplied.discard(mapping)
    bindings, owner = _constructor_bindings(
        units, factory, call, table, imports, resolve, mapping=mapping
    )
    if bindings is None:
        return supplied, owner
    if bindings.get(table) != table:
        return None
    return {key for key in supplied if bindings.get(key) == key}, owner


def _inherited_position(units: list[CodeUnit], job: str) -> bool:
    # A generated constructor orders inherited fields before local fields.
    # The outline can omit the decorator, so check potential fields directly.
    outlines = [u for u in units if u.kind == "class_skeleton" and unnumbered(u.symbol) == job]
    if not job or len(outlines) != 1:
        return True
    unit = outlines[0]
    if unit.elided or unit.symbol != job or len(unit.body) > MAX_BODY_CHARS:
        return True
    parent = _outline_class(_outline_source(unit), bare_name(job))
    return parent is None or bool(parent.bases) or _first_positional(parent, False) != ""


def _class_inputs(
    units: list[CodeUnit], owner: ast.ClassDef, imports: _Bindings
) -> tuple[ast.FunctionDef | None, set[str], str] | None:
    """The initializer and the ranked entry can come from different bases."""
    # A base without an initializer can still override the ranked entry's delegates.
    module, name = _base_binding(owner, imports)
    job = ""
    if name:
        matches = set()
        for unit in units:
            if unit.kind not in {"function", "class_skeleton"}:
                continue
            scope = unnumbered(unit.symbol)
            if unit.kind == "function":
                scope = scope.rpartition("::")[0]
            origin, _, owner_name = scope.partition("::")
            if owner_name == name and (not module or origin == module):
                matches.add(scope)
        if len(matches) > 1:
            return None
        job = next(iter(matches), "")
    initializers = [
        n
        for n in owner.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "__init__"
    ]
    if initializers:
        if len(initializers) != 1 or not isinstance(initializers[0], ast.FunctionDef):
            return None
        return initializers[0], set(), job
    forwarded = _generated_fields(owner)
    if forwarded is None or (forwarded and owner.bases and _inherited_position(units, job)):
        return None
    return None, forwarded, job


def _factory_nodes(
    units: list[CodeUnit],
    factory: ast.FunctionDef,
    table: str,
    imports: _Bindings,
    resolve: _ResolveImports,
    item_readers: frozenset[str],
) -> _Factory | None:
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
                    field = target if stmt in fields else ""
                case _:
                    return None
        constructor = None
        job = ""
        if owner := fields.get(stmt):
            match factory.body[-1]:
                case ast.Return(value=ast.Name(id=name)) if (
                    name == owner.name and _copy(call) and not _mutated(nodes, field)
                ):
                    if any(_class_rebound(factory, parent, base=True) for parent in owner.bases):
                        return None
                    if not (inputs := _class_inputs(units, owner, imports)):
                        return None
                    constructor, forwarded, job = inputs
                case _:
                    return None
        else:
            if not (handoff := _handoff(units, factory, stmt, call, table, imports, resolve)):
                return None
            forwarded, job = handoff
        for method in methods:
            bases = (
                _base_initializers(units, owner, imports)
                if owner and method is constructor
                else None
            )
            if not (checked := _method_sources(method, bases=bases, class_field=field)):
                return None
            source, supplied = checked
            nodes.extend(source)
            if field and _mutated(source, field):
                return None
            if method is constructor:
                forwarded = supplied
        return _Factory(nodes, table, field, forwarded, job, constructor, owner, item_readers)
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


def _namespace(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == "__dict__"
        or isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "vars"
    )


def _namespace_write(call: ast.Call, target: str) -> bool:
    """An instance dictionary and a low-level setter can both replace a stored table."""
    if not isinstance(call.func, ast.Attribute):
        return False
    name = call.func.attr
    args = call.args
    if name == "__setattr__" and len(args) >= 2:
        key = args[-2]
    elif name == "__delattr__" and args:
        key = args[-1]
    elif _namespace(call.func.value):
        if name in {"update", "__ior__"}:
            if any(k.arg in (target, None) for k in call.keywords):
                return True
            return any(
                not isinstance(arg, ast.Dict)
                or any(not isinstance(k, ast.Constant) or k.value == target for k in arg.keys)
                for arg in args
            )
        if name not in {"pop", "__setitem__", "__delitem__"} or not args:
            return name in {"clear", "popitem"}
        key = args[0]
    else:
        return False
    return not isinstance(key, ast.Constant) or key.value == target


def _mutated(nodes: list[ast.AST], target: str, *, field_only: bool = False) -> bool:
    """Only the verified factory handoff may pass a table to an unknown callable."""
    if writes_attribute(nodes, {target}):
        return True
    aliases = _table_aliases(nodes, target)
    alias_names = {alias.id for alias in aliases}
    # A caller can pass an unrelated argument with the same name as a stored field.
    names = alias_names if field_only else {target, *alias_names}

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
            case ast.Subscript(value=obj, slice=key):
                if not isinstance(node.ctx, ast.Load) and (
                    table(obj)
                    or _namespace(obj)
                    and (not isinstance(key, ast.Constant) or key.value == target)
                ):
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
                if _namespace_write(node, target) or (
                    not _copy(node)
                    and (any(map(table, node.args)) or any(table(k.value) for k in node.keywords))
                ):
                    return True
            case ast.Compare() | ast.UnaryOp(op=ast.Not()):
                continue
            case ast.expr() | ast.Return():
                # A merge, conditional selection or escape can change the eventual dispatch.
                if any(table(n) for n in ast.iter_child_nodes(node) if isinstance(n, ast.expr)):
                    return True
    return False


def _exposes_receiver(
    nodes: list[ast.AST], receiver: str, fields: set[str], forwarded: set[ast.AST]
) -> bool:
    """A helper can replace stored fields through the object or a bound method."""
    uses = {
        n.value
        for n in nodes
        if isinstance(n, ast.Attribute) and (isinstance(n.ctx, ast.Store) or n.attr in fields)
    }
    bases = {
        call.func.value
        for call in forwarded
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    }
    # Explicit namespace writes are checked separately for each field.
    for node in nodes:
        match node:
            case ast.Call(func=ast.Attribute(value=obj, attr="__setattr__" | "__delattr__")):
                uses.add(obj)
                if isinstance(obj, ast.Name) and obj.id == "object" and node.args:
                    uses.add(node.args[0])
            case ast.Call(func=ast.Name(id="setattr" | "delattr"), args=[obj, *_]):
                uses.add(obj)
            case ast.Subscript(value=ns) | ast.Call(func=ast.Attribute(value=ns)) if _namespace(ns):
                if isinstance(ns, ast.Attribute):
                    uses.add(ns.value)
                elif isinstance(ns, ast.Call):
                    uses.update(ns.args)
    for node in nodes:
        match node:
            case ast.Name(id=name) if name == receiver and node not in uses:
                return True
            case ast.Call(func=ast.Name(id="super")) if node not in bases:
                return True
    return False


def _method_sources(
    method: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    bases: list[CodeUnit] | None = None,
    class_field: str = "",
) -> tuple[list[ast.AST], set[str]] | None:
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
                        checked = _method_sources(base, bases=[], class_field=class_field)
                        if checked is None:
                            return None
                        inherited, stored = checked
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
    if method.name == "__init__" and _exposes_receiver(nodes, receiver, params, forwarded):
        # The helper may also shadow the registered table on this instance.
        return None
    if method.decorator_list or isinstance(method, ast.AsyncFunctionDef):
        supplied.clear()
    visible = [n for n in nodes if n not in forwarded] + inherited
    # Storing the constructor input does not preserve it across later writes.
    if method.name == "__init__" and len(args) > 1:
        mapping = args[1].arg
        if mapping in supplied and _mutated(visible, mapping):
            supplied.discard(mapping)
    return visible, supplied

"""Find the Python handlers registered for the literal keys in an example."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search import public_import
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import (
    asks_for_implementation,
    is_generated_file,
)
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.python_context_manager import _arguments, _owner_rebound
from server.code.app.search.python_handler_loops import (
    _alias_resolver,
    _input_field,
    _iterates_handlers,
    _recursive_factory,
)
from server.code.app.search.python_handler_registration import (
    _CallImports,
    _delegate_imports,
    _exports_match,
    _HandlerImport,
    _imported,
    _InputKeys,
    _method_aliases,
    _registration,
    _result_proof,
    _stable_imports,
    _statements,
    _targets,
)
from server.code.app.search.python_handler_tables import (
    _TABLE_ROLES,
    _base_initializers,
    _copy_source,
    _Factory,
    _method_sources,
    _module_alias,
    _mutated,
)
from server.code.app.search.python_operations import _consistent, _methods, _names_owner
from server.code.app.search.ranked_python import (
    adjacent_source,
    plain_function,
    production_source,
    source_lines,
)
from server.code.app.search.receiver_methods import (
    _method,
    _outline_class,
    _outline_source,
    _replaced,
)
from server.code.app.search.related_methods import _eligible, _order, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import STATEMENT_FLOOR_S
from server.code.domain.extract.lang_python import module_scope
from server.code.domain.extract.py_member_reads import (
    _binding_nodes,
)
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit
from server.observability import degradations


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
) -> tuple[ast.Call, CodeUnit, ast.Call] | None:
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
    return None if _overrides_table(action, params) else (call, entry, action)


@dataclass(frozen=True, slots=True)
class _Dispatch:
    scope: str
    name: str
    # A registration alone does not identify the object passed to a handler.
    owns_job: bool | None = True
    # A helper can mutate an explicit argument without owning the callback table.
    job_arg: int | str | None = None

    def job_parameter(self, params: list[ast.arg], receiver: str) -> str:
        if self.owns_job:
            return receiver
        if isinstance(self.job_arg, str):
            return self.job_arg
        if self.job_arg is not None:
            index = self.job_arg + (1 if receiver else 0)
            if index < len(params):
                return params[index].arg
        return ""


def _scope_imports(
    imports: _CallImports, module: str, nodes: list[ast.AST]
) -> dict[str, tuple[str, str]] | None:
    bindings = imports.bindings(module, nodes)
    if not bindings:
        return bindings
    stable = _stable_imports(nodes, bindings)
    return {name: target for name, target in bindings.items() if name.partition(".")[0] in stable}


def _child_type(
    target: ast.expr | None, module: str, bindings: dict[str, tuple[str, str]], counts: Counter[str]
) -> str:
    """Resolve the constructor where the child is built, even if a handler uses it elsewhere."""
    match target:
        case ast.Name(id=name) if not counts[name] or name in bindings:
            module, owner = bindings.get(name, (module, name))
        case ast.Attribute(value=obj, attr=owner):
            binding = bindings.get(_module_alias(obj))
            if not binding or binding[1]:
                return ""
            module = binding[0]
        case _:
            return ""
    return f"{module}::{owner}" if owner else ""


def _record_child_types(
    fields: dict[str, set[str]],
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    module: str,
    imports: _CallImports,
) -> bool:
    # Initializers and sibling methods can reuse a local name for unrelated objects.
    body = _binding_nodes(ast.Module(body=fn.body, type_ignores=[]))
    nodes = [n for n in body if not isinstance(n, ast.arg)]
    nodes.extend(n for n in ast.iter_child_nodes(fn.args) if isinstance(n, ast.arg))
    assignments = [
        (target, node.value)
        for node in nodes
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Attribute)
    ]
    if not assignments:
        return True
    counts = binding_counts(nodes)
    resolve = _alias_resolver(nodes, counts)
    params = fn.args.posonlyargs + fn.args.args
    receiver = params[0].arg if params else ""
    # A closure can initialize a job it returns instead of a method receiver.
    last = fn.body[-1]
    result = last.value if isinstance(last, ast.Return) else None
    bindings = None
    for target, value in assignments:
        obj = resolve(target.value)
        if not (
            isinstance(obj, ast.Name)
            and obj.id == receiver
            or isinstance(result, ast.Name)
            and isinstance(target.value, ast.Name)
            and target.value.id == result.id
        ):
            continue
        call = resolve(value)
        if not isinstance(call, ast.Call):
            continue
        if bindings is None:
            bindings = _scope_imports(imports, module, nodes)
            if bindings is None:
                return False
        if owner := _child_type(resolve(call.func), module, bindings, counts):
            fields.setdefault(target.attr, set()).add(owner)
    return True


def _refers_to(value: ast.expr | None, *names: str) -> bool:
    return isinstance(value, ast.Name) and value.id in names


def _passed_job(
    call: ast.Call, parameter: str, resolve: Callable[[ast.expr], ast.expr | None]
) -> int | str | None:
    if not parameter:
        return None
    for index, arg in enumerate(call.args):
        if _refers_to(resolve(arg), parameter):
            return index
    for keyword in call.keywords:
        if _refers_to(resolve(keyword.value), parameter):
            return keyword.arg
    return None


def _dispatch_receiver(
    nodes: list[ast.AST],
    receiver: str,
    job_parameter: str,
    counts: Counter[str],
    field: str,
    targets: dict[str, _Dispatch],
    children: dict[str, set[str]],
    choices: set[ast.BoolOp],
    module: str,
    imports: _CallImports,
    current: _Dispatch,
    pending: set[_Dispatch],
) -> bool | None:
    """An indexed call must use the registered map. Only the original job owns the callback."""
    resolve = _alias_resolver(nodes, counts)

    bindings = _scope_imports(imports, module, nodes)
    if bindings is None:
        return None
    same_job = True
    for call in nodes:
        if not isinstance(call, ast.Call):
            continue
        job = (
            current.owns_job if call.args and _refers_to(resolve(call.args[0]), receiver) else False
        )
        argument = _passed_job(call, job_parameter, resolve)
        match resolve(call.func):
            case None | ast.BoolOp() | ast.IfExp():
                return None
            case ast.Name(id=name) if not counts[name] or name in bindings:
                owner, symbol = bindings.get(name, (module, name))
                if symbol:
                    pending.add(_Dispatch(owner, symbol, job, None if job else argument))
                continue
            case ast.Attribute(value=obj, attr=name):
                child = resolve(obj)
                if _refers_to(child, job_parameter):
                    # A helper can call a job method without owning the callback table.
                    pending.add(
                        _Dispatch("", name) if current.owns_job else _Dispatch("", name, False, 0)
                    )
                elif _refers_to(child, receiver):
                    if current.owns_job is False:
                        pending.add(_Dispatch(current.scope, name, False, argument))
                elif isinstance(child, ast.Attribute) and _refers_to(
                    resolve(child.value), receiver, job_parameter
                ):
                    for owner in children.get(child.attr, ()):
                        pending.add(_Dispatch(owner, name, False, argument))
                elif isinstance(child, ast.Call) and (
                    owner := _child_type(resolve(child.func), module, bindings, counts)
                ):
                    pending.add(_Dispatch(owner, name, False, argument))
                elif (binding := bindings.get(_module_alias(child))) and not binding[1]:
                    pending.add(_Dispatch(binding[0], name, job, None if job else argument))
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
        registered = (
            isinstance(source, ast.Attribute)
            and source.attr == field
            and _refers_to(resolve(source.value), receiver)
        )
        if current.owns_job is False or not (source in choices or registered):
            return None
        index = resolve(key)
        if not isinstance(index, ast.Constant) or index.value not in targets:
            return None
        if job is False:
            same_job = False
            target = targets[index.value]
            pending.add(_Dispatch(target.scope, target.name, False, argument))
        elif job:
            pending.add(targets[index.value])
    return same_job


def _entry_nodes(
    fn: ast.FunctionDef,
    table: str,
    targets: dict[str, _Dispatch],
    children: dict[str, set[str]],
    module: str,
    imports: _CallImports,
    current: _Dispatch,
    pending: set[_Dispatch],
) -> tuple[list[ast.AST], bool] | None:
    """Only a job passed through to the first parameter can own the registered table."""
    nodes = list(ast.walk(fn))
    params = fn.args.posonlyargs + fn.args.args
    counts = binding_counts(nodes)
    # A child method keeps its receiver for further calls, but never owns the job's map.
    bound = current.owns_job is not False or "::" in current.scope
    if bound and (not params or counts[params[0].arg] != 1):
        return None
    receiver = params[0].arg if bound else ""
    parameter = current.job_parameter(params, receiver)
    if parameter and counts[parameter] != 1:
        return None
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
    same_job = _dispatch_receiver(
        nodes,
        receiver,
        parameter,
        counts,
        table,
        targets,
        children,
        choices,
        module,
        imports,
        current,
        pending,
    )
    if same_job is None:
        return None
    body = [node for node in nodes if node not in choices]
    if receiver and parameter and receiver != parameter:
        # Replacing a field on a separate child leaves the job's field intact.
        # Keep writes through the field, which may still alias the input.
        resolve = _alias_resolver(nodes, counts)
        body = [
            node
            for node in body
            if not (
                isinstance(node, ast.Attribute)
                and isinstance(node.ctx, (ast.Store, ast.Del))
                and _refers_to(resolve(node.value), receiver)
            )
        ]
    return body, same_job


@dataclass(slots=True)
class _DispatchSources:
    definitions: dict[tuple[str, str], list[ast.FunctionDef | ast.AsyncFunctionDef | None]]
    delegates: dict[tuple[str, str], list[CodeUnit]]
    origins: dict[ast.AST, str]
    children: dict[str, set[str]]
    nodes: list[ast.AST]
    complete: bool
    remaining: int
    initializers: list[ast.FunctionDef | ast.AsyncFunctionDef | None]
    overrides: set[ast.AST] = field(default_factory=set)
    callers: list[list[ast.AST]] = field(default_factory=list)
    delegated_input: str = ""


def _neighbor_function(
    sources: _DispatchSources, part: CodeUnit, rest: list[CodeUnit], name: str
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    size = len(part.body) + sum(len(u.body) for u in rest)
    if size > sources.remaining:
        return None
    sources.remaining -= size
    if source := adjacent_source(part, rest):
        fn = python_function(source)
        if fn and fn.name == name:
            return fn
    return None


def _neighbors(
    units: list[CodeUnit],
    entry: CodeUnit,
    module: str,
    factory: _Factory,
    imports: _CallImports,
) -> _DispatchSources | None:
    """Read factory helpers and methods on child objects only when a call reaches them."""
    # An inherited entry can run on a subclass with its own initializer and delegates.
    entry_owner = entry.symbol.rpartition("::")[0]
    owners = {entry_owner, factory.job} - {""}
    scopes = {module, *owners, *(owner.partition("::")[0] for owner in owners)}
    groups: dict[tuple[str, str], list[CodeUnit]] = {}
    sources = _DispatchSources({}, {}, {}, {}, [], True, 4 * MAX_BODY_CHARS, [])
    if factory.constructor:
        sources.initializers.append(factory.constructor)
    uses_base = factory.uses_base_initializer
    for unit in units:
        if unit.kind != "function" or unit.symbol == entry.symbol:
            continue
        prefix, _, name = unnumbered(unit.symbol).rpartition("::")
        if prefix in owners and name == "__init__" and not uses_base:
            continue
        if prefix in scopes:
            groups.setdefault((unit.path, unit.symbol), []).append(unit)
        elif "::" not in prefix and unit.path.endswith(".py"):
            sources.delegates.setdefault((prefix, name), []).append(unit)
        if prefix.count("::") == 1:
            sources.delegates.setdefault((prefix, name), []).append(unit)
    # A missing piece rules out the callback. Other bodies can still show a table write.
    for part, *rest in groups.values():
        prefix, _, name = unnumbered(part.symbol).rpartition("::")
        fn = _neighbor_function(sources, part, rest, name)
        if prefix in owners and factory.class_field and name == "__init__" and not fn:
            return None
        # An entry can be inherited. Only the constructed class determines
        # which positional parameter receives the example input.
        if name == "__init__" and prefix == factory.job and not factory.constructor:
            sources.initializers.append(fn)
        key = ("" if prefix in owners else prefix, name)
        sources.definitions.setdefault(key, []).append(fn)
        if not fn:
            sources.complete = False
            continue
        if prefix == factory.job and prefix != entry_owner:
            sources.overrides.add(fn)
        sources.origins[fn] = prefix.partition("::")[0]
        if fn.name == "__init__":
            bases = _base_initializers(units, part, imports.bindings(sources.origins[fn], []))
            if not (checked := _method_sources(fn, bases=bases, class_field=factory.class_field)):
                return None
            nodes, _ = checked
            if bases:
                module_name = bases[0].symbol.partition("::")[0]
                local = set(ast.walk(fn))
                for base in nodes:
                    if (
                        isinstance(base, ast.FunctionDef)
                        and base not in local
                        and base.name == "__init__"
                    ):
                        if not _record_child_types(sources.children, base, module_name, imports):
                            return None
        else:
            nodes = list(ast.walk(fn))
        if not _record_child_types(sources.children, fn, sources.origins[fn], imports):
            return None
        sources.nodes.extend(nodes)
    return sources


def _dispatch_methods(
    sources: _DispatchSources, current: _Dispatch, owner: ast.ClassDef | None
) -> list[ast.FunctionDef] | None:
    key = (current.scope, current.name)
    if pieces := sources.delegates.pop(key, []):
        sources.remaining -= sum(len(p.body) for p in pieces)
        if (
            sources.remaining < 0
            or len({(p.path, p.symbol) for p in pieces}) != 1
            or not (helper := plain_function(pieces[0], pieces[1:]))
        ):
            return None
        sources.definitions[key] = [helper]
        sources.origins[helper] = pieces[0].symbol.partition("::")[0]
        sources.nodes.extend(ast.walk(helper))
    methods = []
    candidates = sources.definitions.get(key, [])
    local = owner and any(method in owner.body for method in candidates)
    for method in candidates:
        if not isinstance(method, ast.FunctionDef) or method.decorator_list:
            return None
        # Even an empty method on the returned class overrides the base.
        if not _concrete(method) and (
            (owner and method in owner.body) or (not local and method in sources.overrides)
        ):
            return None
        methods.append(method)
    # A receiver can have a protocol declaration alongside the implementation.
    # Combining two implementations would follow calls an override bypasses.
    if len(methods) > 1 and (current.scope or sum(map(_concrete, methods)) > 1):
        return None
    return methods


def _concrete(fn: ast.FunctionDef) -> bool:
    # A protocol may declare a method with only a docstring, pass or ellipsis.
    return any(
        not (
            isinstance(stmt, ast.Pass)
            or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
        )
        for stmt in fn.body
    )


def _competing_exit(
    fn: ast.FunctionDef, nodes: list[ast.AST], entry: str, *, handler: bool
) -> bool:
    """A guarded call in an entry or a delegate need not run at all."""
    params = fn.args.posonlyargs + fn.args.args

    def reentry(expr: ast.expr | None) -> bool:
        # A delegate may hand the operation back to the same job.
        return (
            bool(params)
            and isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == entry
            and isinstance(expr.func.value, ast.Name)
            and expr.func.value.id == params[0].arg
            and not any(isinstance(n, ast.Call) and n is not expr for n in ast.walk(expr))
        )

    def dispatch(expr: ast.expr | None) -> bool:
        # The table and key have already been checked by _dispatch_receiver.
        return (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Subscript)
            and bool(expr.args)
            and isinstance(expr.args[0], ast.Name)
            and expr.args[0].id == params[0].arg
        )

    final = fn.body[-1]
    for node in nodes:
        match node:
            case ast.If(body=[ast.Return(value=value)], orelse=[]) if (
                reentry(value) and isinstance(final, ast.Return) and dispatch(final.value)
            ):
                continue
            case ast.IfExp(body=value, orelse=other) if (
                reentry(value)
                and isinstance(final, ast.Return)
                and final.value is node
                and dispatch(other)
            ):
                continue
            case ast.Return(value=value) if node is not final and not reentry(value):
                return True
            case ast.If() | ast.IfExp() | ast.BoolOp() | ast.Raise() | ast.Assert():
                return True
            case ast.Try() | ast.TryStar() | ast.Match() | ast.For() | ast.While():
                return True
            # A registered handler can map each nested input without filtering it.
            case ast.comprehension(ifs=[], iter=ast.Name(id=name), is_async=0) if (
                handler and len(params) > 1 and name == params[1].arg
            ):
                continue
            case ast.comprehension() | ast.Lambda() | ast.ClassDef() | ast.AsyncFunctionDef():
                return True
            case ast.FunctionDef() if node is not fn:
                return True
    return False


def _entry_sources(
    units: list[CodeUnit],
    hidden: list[CodeUnit],
    entry: CodeUnit,
    module: str,
    factory: _Factory,
    factory_module: str,
    imports: _CallImports,
) -> tuple[_DispatchSources, ast.FunctionDef | None] | None:
    if not (sources := _neighbors(units, entry, module, factory, imports)):
        return None
    first = plain_function(entry, hidden)
    entry_module = entry.symbol.partition("::")[0]
    # The ranked entry can be a protocol whose implementation lives inside the factory.
    definitions = sources.definitions
    classes = [node for node in factory.nodes if isinstance(node, ast.ClassDef)]
    for n in factory.nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.setdefault(("", n.name), []).append(n)
            origin = factory_module
            if n.name == "__init__" and len(classes) == 1 and n not in classes[0].body:
                bases = _base_initializers(
                    units, classes[0], imports.bindings(factory_module, factory.nodes)
                )
                if not bases:
                    return None
                origin = bases[0].symbol.partition("::")[0]
            sources.origins[n] = origin
            if not _record_child_types(sources.children, n, origin, imports):
                return None
    if first:
        definitions.setdefault(("", first.name), []).append(first)
        if not _record_child_types(sources.children, first, entry_module, imports):
            return None
    elif not _source_intact(entry, hidden, factory.field):
        return None
    return sources, first


def _method_writes(visible: list[ast.AST], methods: set[str]) -> bool:
    # The class passed to this hook is a future subclass, not the class
    # returned by the factory. Other receivers still need checking.
    subclass = {
        node
        for hook in visible
        if isinstance(hook, ast.FunctionDef)
        and hook.name == "__init_subclass__"
        and hook.args.args
        and not binding_counts(_binding_nodes(ast.Module(body=hook.body, type_ignores=[])))[
            hook.args.args[0].arg
        ]
        for statement in hook.body
        if isinstance(statement, ast.Assign)
        for node in statement.targets
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == hook.args.args[0].arg
    }
    return writes_attribute(
        (n for n in visible if n not in subclass), methods, dynamic=False
    ) or any(
        writes_attribute(ast.walk(fn), methods, dynamic=False)
        for fn in visible
        if isinstance(fn, ast.FunctionDef) and fn.name == "__init__"
    )


def _receiver_replaced(units: list[CodeUnit], owners: set[str], targets: set[str]) -> bool:
    """An inherited call can resolve to a class variable instead of a method."""
    remaining = 4 * MAX_BODY_CHARS
    declarations: dict[str, dict[str, dict[int, str]]] = {}
    for unit in units:
        symbol = unnumbered(unit.symbol)
        outline = unit.kind == "class_skeleton"
        scope = symbol if outline else symbol.rpartition("::")[0]
        if scope not in owners:
            continue
        name = bare_name(scope)
        headers = declarations.setdefault(unit.path, {}).setdefault(name, {})
        if not outline:
            continue
        remaining -= len(unit.body)
        if remaining < 0 or unit.elided:
            return True
        source = _outline_source(unit)
        headers[unit.start_line] = source.partition("\n")[0].strip()
        if any(target in source for target in targets):
            cls = _outline_class(source, name)
            if not cls or _method_aliases(cls, targets):
                return True
    return any(
        _replaced(unit, names, targets) for unit in units if (names := declarations.get(unit.path))
    )


def _helpers_replaced(
    sources: _DispatchSources, seen: set[_Dispatch], imports: _CallImports
) -> bool:
    """An assignment can replace a visible helper in its own module or via a module alias."""
    helpers: dict[str, set[str]] = {}
    for call in seen:
        if call.scope and "::" not in call.scope and (call.scope, call.name) in sources.definitions:
            helpers.setdefault(call.scope, set()).add(call.name)
    for module in helpers.keys() | imports.modules.keys():
        names = helpers.get(module, set())
        attributes = {
            name
            for target, member in imports.modules.get(module, {}).values()
            if not member
            for name in helpers.get(target, ())
        }
        if not (protected := names | attributes):
            continue
        path = imports.paths.get(module, "")
        candidates = [
            u for u in imports.statements.get(path, []) if any(name in u.body for name in protected)
        ]
        imports.remaining -= sum(len(u.body) for u in candidates)
        if imports.remaining < 0 or (pieces := _statements(candidates, path, protected)) is None:
            return True
        nodes = [n for _, tree in pieces for n in _binding_nodes(tree)]
        if names & binding_counts(nodes).keys() or (
            attributes and writes_attribute(nodes, attributes)
        ):
            return True
    return False


def _receiver_changed(
    units: list[CodeUnit],
    sources: _DispatchSources,
    factory: _Factory,
    entry: CodeUnit,
    methods: set[str],
) -> bool:
    # The caller can change the input before the delegated method collects the handlers.
    if sources.delegated_input and any(
        _mutated(nodes, sources.delegated_input, field_only=True) for nodes in sources.callers
    ):
        return True
    # A class with no bases can implement the ranked protocol structurally.
    if not factory.owner or factory.owner.bases:
        owners = {entry.symbol.rpartition("::")[0], factory.job} - {""}
        targets = methods | {"__init__"} if factory.uses_base_initializer else methods
        if _receiver_replaced(units, owners, targets):
            return True
    return _method_writes(sources.nodes + factory.nodes, methods)


def _callback_sources(
    units: list[CodeUnit],
    hidden: list[CodeUnit],
    entry: CodeUnit,
    action: ast.Call,
    module: str,
    factory: _Factory,
    targets: dict[str, _Dispatch],
    keys: _InputKeys,
    factory_module: str,
    imports: _CallImports,
    methods: set[str],
    called: set[str],
) -> tuple[list[ast.AST] | None, bool]:
    """Public helpers and receiver methods can change a callback without ranking for a slot."""
    if not (
        context := _entry_sources(units, hidden, entry, module, factory, factory_module, imports)
    ):
        return None, False
    sources, first = context
    complete = first is not None and sources.complete
    entry_module = entry.symbol.partition("::")[0]
    # Check each receiver once, including handlers known only from the registration.
    handlers = {target.name for target in targets.values()}
    registered = {_Dispatch(module, name, None) for name in handlers}
    root = _Dispatch("", bare_name(entry.symbol))
    pending = {root}
    concrete = False
    reached: set[str] = set()
    seen: set[_Dispatch] = set()
    while pending or registered:
        # Check the entry path before inspecting registrations for writes.
        # A visible implementation can completely bypass a registered handler.
        if not pending:
            if concrete and not handlers <= reached:
                return None, False
            called.update(call.name for call in seen)
            pending, registered = registered, set()
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if current.scope == module and current.name in handlers:
            reached.add(current.name)
            if current.owns_job is False:
                complete = False
        matches = _dispatch_methods(sources, current, factory.owner)
        if matches is None:
            return None, False
        for method in matches:
            origin = sources.origins.get(method, current.scope or entry_module)
            checked = _entry_nodes(
                method, factory.field, targets, sources.children, origin, imports, current, pending
            )
            if not checked:
                return None, False
            body, same_job = checked
            if current == root and _concrete(method):
                concrete = True
            if current.owns_job and _iterates_handlers(
                method,
                body,
                factory,
                sources.initializers,
                action if current == root else None,
                multiple=len(keys.outer) > 1,
                all_registered=keys.outer <= targets.keys(),
            ):
                if current != root:
                    sources.delegated_input = _input_field(factory, sources.initializers)
                direct = [target for key, target in targets.items() if key in keys.outer]
                if (
                    method in factory.nodes
                    and len(direct) == 1
                    and len(targets) == 2
                    and (
                        recursive := _recursive_factory(
                            factory,
                            root.name,
                            sources.definitions.get((module, direct[0].name), []),
                            methods,
                            all_registered=keys.nested <= targets.keys(),
                        )
                    )
                    is not None
                ):
                    reached.update(handlers)
                    complete = complete and recursive
                else:
                    pending.update(direct)
            elif current.owns_job or current.job_arg is not None:
                if _competing_exit(
                    method,
                    body,
                    root.name if current.owns_job and current != root else "",
                    handler=current.scope == module and current.name in handlers,
                ):
                    return None, False
                sources.callers.append(body)
            complete = complete and same_job
            if method is first:
                sources.nodes.extend(body)
    # Initializers omit writes that store an unchanged argument. Even those can shadow a method.
    methods.update(call.name for call in seen if not call.scope)
    if _helpers_replaced(sources, seen, imports) or _receiver_changed(
        units, sources, factory, entry, methods
    ):
        return None, False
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
    action: ast.Call,
    fixed: int,
) -> tuple[tuple[int, ...], public_import.RankedSources | None] | None:
    units = rows + hidden
    imports = _delegate_imports(units)
    if not isinstance(setup.func, ast.Name) or not (
        registration := _registration(units, setup.func.id, imports)
    ):
        return None
    unit, table, factory, definition = registration
    requested, keys = _targets(setup.args[0], table)
    targets = dict.fromkeys(requested.values())
    aliases, names = {alias for alias, _ in targets}, {name for _, name in targets}
    if len(aliases) != 1 or len(names) >= _FIRST_PAGE or writes_attribute(factory.nodes, names):
        return None
    if _rebound(query, module_scope(unit.path), setup.func.id):
        return None
    alias = aliases.pop()
    if not (module := _imported(units, unit, setup.func.id, alias, names)):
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
    methods, called = set[str](), set[str]()
    sources, complete = _callback_sources(
        units,
        hidden,
        entry,
        action,
        module,
        factory,
        {key: _Dispatch(module, name) for key, (_, name) in requested.items()},
        keys,
        module_scope(unit.path),
        imports,
        methods,
        called,
    )
    if sources is None or _mutated(sources, factory.field):
        return None
    if not (
        proof := _result_proof(
            units, unit, definition, factory.field, _HandlerImport(alias, module, names), methods
        )
    ):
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
    # A different branch can call a visible helper instead of a registered handler.
    # Keep the original page when grouping would hide that implementation.
    if any(
        i not in selected and bare_name(unnumbered(rows[i].symbol)) in called
        for i in range(fixed, min(len(rows), _FIRST_PAGE))
    ):
        return None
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

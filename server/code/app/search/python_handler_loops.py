"""Recognize repeated dispatch through a table supplied to a Python factory."""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_context_manager import _arguments
from server.code.app.search.python_handler_tables import (
    _bound_fields,
    _Factory,
    _mutated,
    _positional_field,
)


def _alias_resolver(
    nodes: list[ast.AST], counts: Counter[str]
) -> Callable[[ast.expr], ast.expr | None]:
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

    return resolve


def _input_field(
    factory: _Factory, initializers: list[ast.FunctionDef | ast.AsyncFunctionDef | None]
) -> str:
    """The example supplies a single positional mapping to the constructor."""
    if initializers:
        if len(initializers) != 1 or not isinstance(init := initializers[0], ast.FunctionDef):
            return ""
        args = init.args.posonlyargs + init.args.args
        return args[1].arg if len(args) > 1 and args[1].arg in factory.forwarded else ""
    return _positional_field(factory.owner, factory.forwarded) if factory.owner else ""


@dataclass(frozen=True, slots=True)
class _LoopInput:
    receiver: str
    field: str
    mapping: str
    aliases: dict[str, ast.Assign]
    generated: ast.ClassDef | None
    item_readers: frozenset[str]
    all_registered: bool


def _input_aliases(
    fn: ast.FunctionDef, action: ast.Call | None, counts: Counter[str], mapping: str
) -> dict[str, ast.Assign]:
    """An optional input aliases the stored mapping only on the branch the caller takes."""
    params = fn.args.posonlyargs + fn.args.args
    bound = _arguments(fn, action, bound=True) if action else None
    missing = {
        arg.arg
        for arg, default in zip(reversed(params), reversed(fn.args.defaults), strict=False)
        if bound is not None
        and isinstance(value := bound.get(arg.arg, default), ast.Constant)
        and value.value is None
        and counts[arg.arg] == 2
    }
    assignments = list(fn.body)
    for stmt in fn.body:
        match stmt:
            case ast.If(
                test=ast.Compare(
                    left=ast.Name(id=name), ops=[op], comparators=[ast.Constant(value=None)]
                )
            ) if name in missing:
                if isinstance(op, ast.Is):
                    assignments.extend(stmt.body)
                elif isinstance(op, ast.IsNot):
                    assignments.extend(stmt.orelse)
    return {
        target.id: stmt
        for stmt in assignments
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.value, ast.Attribute)
        and isinstance(stmt.value.value, ast.Name)
        and stmt.value.value.id == params[0].arg
        and stmt.value.attr == mapping
        for target in stmt.targets
        if isinstance(target, ast.Name) and counts[target.id] == 1 + (target.id in missing)
    }


def _impossible_guard(test: ast.expr, inputs: _LoopInput) -> bool:
    """A literal dictionary cannot satisfy a boolean or null identity test."""
    terms = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or) else [test]
    for term in terms:
        match term:
            case ast.Compare(
                left=left, ops=[ast.Is()], comparators=[ast.Constant(value=True | False | None)]
            ):
                match left:
                    case ast.Name(id=name) if (
                        name in inputs.aliases and inputs.aliases[name].lineno < term.lineno
                    ):
                        continue
                    case ast.Attribute(value=ast.Name(id=obj), attr=field) if (
                        obj == inputs.receiver and field == inputs.mapping
                    ):
                        continue
        return False
    return True


def _exits_before(nodes: list[ast.AST], loop: ast.For, inputs: _LoopInput) -> bool:
    exits = {n for n in nodes if isinstance(n, (ast.Return, ast.Raise)) and n.lineno < loop.lineno}
    if not exits:
        return False
    for node in nodes:
        if isinstance(node, ast.If) and _impossible_guard(node.test, inputs):
            for stmt in node.body:
                exits.difference_update(ast.walk(stmt))
    return bool(exits)


def _item_mapping(call: ast.Call, readers: frozenset[str]) -> ast.expr | None:
    """An arbitrary iterator can substitute unrelated keys and values."""
    match call:
        case ast.Call(func=ast.Attribute(value=mapping, attr="items"), args=[], keywords=[]):
            return mapping
        case ast.Call(func=ast.Name(id=name), args=[mapping], keywords=[]) if name in readers:
            return mapping
    return None


def _handler_slots(
    value: ast.expr, source: _LoopInput, iterations: set[ast.Call]
) -> tuple[int, int] | None:
    """Locate both the handler and the input it receives in each collected tuple."""
    if (
        isinstance(value, ast.IfExp)
        and isinstance(value.body, ast.List)
        and not value.body.elts
        and _impossible_guard(value.test, source)
    ):
        value = value.orelse
    if (
        not isinstance(value, ast.ListComp)
        or not isinstance(value.elt, ast.Tuple)
        or len(value.generators) != 1
    ):
        return None
    loop = value.generators[0]
    match loop.target:
        case ast.Tuple(elts=[ast.Name(id=key), ast.Name(id=item)]) if key != item:
            pass
        case _:
            return None
    # A membership check on this table cannot drop a registered key.
    match loop.ifs:
        # A comprehension collects every pair before the first handler runs.
        case [] if source.all_registered:
            pass
        case [
            ast.Compare(
                left=ast.Name(id=checked),
                ops=[ast.In()],
                comparators=[ast.Attribute(value=ast.Name(id=obj), attr=table)],
            )
        ] if checked == key and obj == source.receiver and table == source.field:
            pass
        case _:
            return None
    if not isinstance(loop.iter, ast.Call):
        return None
    mapping = _item_mapping(loop.iter, source.item_readers)
    if not (
        isinstance(mapping, ast.Name)
        and mapping.id in source.aliases
        or isinstance(mapping, ast.Attribute)
        and isinstance(mapping.value, ast.Name)
        and mapping.value.id == source.receiver
        and mapping.attr == source.mapping
    ):
        return None
    iterations.add(loop.iter)
    handler_slot = value_slot = None
    for i, part in enumerate(value.elt.elts):
        match part:
            case ast.Subscript(
                value=ast.Attribute(value=ast.Name(id=owner), attr=name), slice=ast.Name(id=index)
            ) if owner == source.receiver and name == source.field and index == key:
                handler_slot = i
            case ast.Name(id=name) if name == item:
                value_slot = i
            case ast.Starred():
                return None
    if handler_slot is None or value_slot is None:
        return None
    return handler_slot, value_slot


def _fresh_cache(owner: ast.ClassDef | None, name: str) -> bool:
    """A prefilled cache can skip collection even for the first call on a new job."""
    if owner is None:
        return False
    for stmt in owner.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name in {
            "__post_init__",
            "__attrs_post_init__",
        }:
            if writes_attribute(ast.walk(stmt), {name}):
                return False
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            continue
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        if not any(isinstance(t, ast.Name) and t.id == name for t in targets):
            continue
        match stmt.value:
            case ast.Constant(value=None):
                continue
            case ast.Call(
                func=ast.Name(id="field") | ast.Attribute(attr="field"), args=[], keywords=options
            ) if any(
                k.arg == "default" and isinstance(k.value, ast.Constant) and k.value.value is None
                for k in options
            ) and all(k.arg in {"default", "init", "repr", "eq"} for k in options):
                continue
        return False
    return True


def _collected(
    nodes: list[ast.AST], source: ast.Name, inputs: _LoopInput, bindings: int
) -> tuple[int, int] | None:
    """Every assignment must read the same table or the cache filled from that table."""
    iterations: set[ast.Call] = set()
    reads = {source}
    caches: set[ast.Attribute] = set()
    loaded: set[str] = set()
    slots = None
    for node in nodes:
        match node:
            case ast.Compare(
                left=ast.Name() as name, ops=[ast.Is()], comparators=[ast.Constant(value=None)]
            ):
                reads.add(name)
            case ast.Assign(targets=targets, value=value) if any(
                isinstance(t, ast.Name) and t.id == source.id for t in targets
            ):
                bindings -= 1
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id == inputs.receiver
                ):
                    loaded.add(value.attr)
                    continue
                indices = _handler_slots(value, inputs, iterations)
                if not indices or (slots and slots != indices):
                    return None
                slots = indices
                for target in targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == inputs.receiver
                    ):
                        caches.add(target)
    if (
        not slots
        or bindings
        or not loaded <= {target.attr for target in caches}
        or any(not _fresh_cache(inputs.generated, name) for name in loaded)
        or (loaded and writes_attribute((n for n in nodes if n not in caches), loaded))
        or any(
            isinstance(n, ast.Name)
            and n.id == source.id
            and isinstance(n.ctx, ast.Load)
            and n not in reads
            for n in nodes
        )
    ):
        return None
    # A generated iterator can read the mapping. Other calls can change it before collection.
    last = max((call.lineno, call.col_offset) for call in iterations)
    before: list[ast.AST] = [
        n
        for n in nodes
        if isinstance(n, (ast.expr, ast.stmt))
        and (n.lineno, n.col_offset) < last
        and n not in iterations
    ]
    # A setup method can replace the input, including through a local alias.
    # Before collection only the known mapping, table and cache reads are safe.
    fields = {inputs.mapping, inputs.field, *loaded}
    reads_of_job = {n.value for n in before if isinstance(n, ast.Attribute) and n.attr in fields}
    if any(
        isinstance(n, ast.Name) and n.id == inputs.receiver and n not in reads_of_job
        for n in before
    ):
        return None
    return None if _mutated(before, inputs.mapping) else slots


def _calls_handler(stmt: ast.stmt, handlers: set[str], receiver: str | None, item: str) -> bool:
    """The first statement must evaluate a handler before any branch can skip it."""
    match stmt:
        case ast.Assign(value=value) | ast.Return(value=value) | ast.Expr(value=value):
            if isinstance(value, (ast.Yield, ast.YieldFrom)):
                value = value.value
            if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
                value = value.values[0]
            match value:
                case ast.Call(
                    func=ast.Name(id=callee), args=[ast.Name(id=arg), ast.Name(id=part), *_]
                ):
                    return (
                        callee in handlers
                        and part == item
                        and (receiver is None or arg == receiver)
                    )
    return False


def _iterates_handlers(
    fn: ast.FunctionDef,
    nodes: list[ast.AST],
    factory: _Factory,
    initializers: list[ast.FunctionDef | ast.AsyncFunctionDef | None],
    action: ast.Call | None,
    *,
    multiple: bool,
    all_registered: bool,
) -> bool:
    """A factory can collect indexed handlers and pass the job to each one in a loop."""
    if not any(isinstance(n, ast.For) for n in nodes) or not (
        mapping := _input_field(factory, initializers)
    ):
        return False
    receiver = (fn.args.posonlyargs + fn.args.args)[0].arg
    counts = binding_counts(nodes)
    aliases = _input_aliases(fn, action, counts, mapping)
    generated = None if initializers else factory.owner
    readers = factory.item_readers if fn in factory.methods else frozenset()
    inputs = _LoopInput(
        receiver, factory.field, mapping, aliases, generated, readers, all_registered
    )
    for loop in fn.body:
        if not (
            isinstance(loop, ast.For)
            and isinstance(loop.iter, ast.Name)
            and isinstance(loop.target, ast.Tuple)
            and not any(isinstance(t, ast.Starred) for t in loop.target.elts)
            and not _exits_before(nodes, loop, inputs)
            and (slots := _collected(nodes, loop.iter, inputs, counts[loop.iter.id]))
        ):
            continue
        # Comprehension targets have their own scope, often with the same names.
        targets = binding_counts(ast.walk(loop.target))
        names = {
            i: item.id
            for i, item in enumerate(loop.target.elts)
            if i in slots and isinstance(item, ast.Name) and targets[item.id] == 1
        }
        if multiple and any(
            isinstance(n, (ast.Break, ast.Return, ast.Raise)) for n in ast.walk(loop)
        ):
            continue
        handler, value = slots
        if len(names) == 2 and _calls_handler(
            loop.body[0], {names[handler]}, receiver, names[value]
        ):
            return True
    return False


def _item_filter(stmt: ast.stmt, mappings: set[str]) -> bool:
    # The requested nested key requires a nonempty mapping.
    while isinstance(stmt, ast.If):
        match stmt.test:
            case (
                ast.Compare(
                    left=ast.Name(id=name),
                    ops=[ast.Is()],
                    comparators=[ast.Constant(value=True | False | None)],
                )
                | ast.UnaryOp(op=ast.Not(), operand=ast.Name(id=name))
            ) if name in mappings:
                if not stmt.orelse:
                    return True
                if len(stmt.orelse) > 1:
                    return False
                stmt = stmt.orelse[0]
            case _:
                return False
    return False


def _iteration_filter(handler: ast.FunctionDef) -> ast.If | None:
    """A handler can check the argument it iterates before yielding any results."""
    args = handler.args.posonlyargs + handler.args.args
    match handler.body:
        case [
            ast.If(
                test=ast.UnaryOp(
                    op=ast.Not(),
                    operand=ast.Call(
                        func=ast.Attribute(value=ast.Name(id=owner), attr=method),
                        args=[ast.Name(id=item), ast.Constant(value=str())],
                        keywords=[],
                    ),
                ),
                body=[ast.Return(value=None)],
                orelse=[],
            ) as guard,
            *rest,
        ] if (
            owner == args[0].arg
            and method.startswith("is_")
            and item in {arg.arg for arg in args[2:]}
            and any(
                isinstance(n, ast.For) and isinstance(n.iter, ast.Name) and n.iter.id == item
                for n in rest
            )
        ):
            return guard
    return None


def _recursive_sites(
    fn: ast.FunctionDef, mappings: set[str], iteration_filter: ast.If | None = None
) -> Iterator[ast.Call | ast.For]:
    """Visit calls on the direct path, stopping at a competing result."""
    generator = any(isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(fn))
    blocks = [fn.body]
    while blocks:
        block = blocks.pop()
        for stmt in block:
            # A generator can visit each nested item. A filter that only
            # skips an item produces no alternative result for that item.
            if isinstance(stmt, ast.For):
                yield stmt
                if generator and block is fn.body:
                    blocks.append(stmt.body)
                break
            if isinstance(stmt, ast.If):
                expr: ast.expr | None = stmt.test
            elif isinstance(stmt, (ast.Return, ast.Expr, ast.AnnAssign, ast.Assign)):
                expr = stmt.value
            else:
                expr = None
            pending = [expr] if expr else []
            while pending:
                part = pending.pop()
                if isinstance(part, ast.Call):
                    yield part
                    pending.extend(part.args)
                elif isinstance(part, (ast.YieldFrom, ast.Yield)) and part.value:
                    pending.append(part.value)
            if generator and (stmt is iteration_filter or _item_filter(stmt, mappings)):
                continue
            if any(
                isinstance(n, (ast.Raise, ast.Break, ast.Return, ast.Continue))
                for n in ast.walk(stmt)
            ):
                break


def _table_copy(factory: _Factory, call: ast.Call, receiver: str, inputs: set[str]) -> bool:
    match call:
        case ast.Call(
            func=ast.Attribute(value=ast.Name(id=obj), attr=method),
            keywords=[ast.keyword(value=ast.Name(id=part)), *_],
        ) if obj == receiver and part in inputs:
            methods = [n for n in factory.methods if n.name == method]
            return len(methods) == 1 and _constructs_copy(
                factory, methods[0], call, part, table_only=True
            )
    return False


def _table_aliases(
    nodes: list[ast.AST], factory: _Factory, receiver: str, inputs: set[str], counts: Counter[str]
) -> set[str]:
    # Check each assignment in its own branch. A copy from a different
    # branch cannot establish the owner of a later table read.
    assignments: Counter[str] = Counter()
    direct: set[str] = set()
    for parent in nodes:
        for block in (getattr(parent, "body", None), getattr(parent, "orelse", None)):
            if not isinstance(block, list):
                continue
            copy = ""
            for stmt in block:
                match stmt:
                    case ast.Assign(
                        targets=[ast.Attribute(value=ast.Name(id=obj), attr=field)],
                        value=ast.Attribute(value=ast.Name(id=source), attr=attr),
                    ) if obj == copy and source == receiver and field == attr != factory.field:
                        continue
                    case ast.Assign(
                        targets=[ast.Name(id=name)],
                        value=ast.Call() as call,
                    ) if _table_copy(factory, call, receiver, inputs):
                        copy = name
                        continue
                    case ast.Assign(
                        targets=[ast.Name(id=name)],
                        value=ast.Attribute(value=ast.Name(id=owner), attr=attr),
                    ) if attr == factory.field and owner in (receiver, copy):
                        assignments[name] += 1
                        if owner == receiver:
                            direct.add(name)
                copy = ""
    return {name for name in direct if counts[name] == assignments[name]}


def _nested_writes(nodes: list[ast.AST], mappings: set[str]) -> bool:
    """A nested dispatch passes its input on. Check visible writes and mapping aliases."""
    # Constructors and iterators consume the input. A standalone call can mutate it directly.
    standalone = {n.value for n in nodes if isinstance(n, ast.Expr)}
    visible = [
        n
        for n in nodes
        if (not isinstance(n, ast.Call) or n in standalone)
        and not (isinstance(n, ast.Tuple) and isinstance(n.ctx, ast.Store))
    ]
    return any(_mutated(visible, name) for name in mappings)


def _table_loop(
    fn: ast.FunctionDef, factory: _Factory, inputs: set[str], *, all_registered: bool
) -> bool:
    """Look for a second dispatch loop over the factory table."""
    nodes = list(ast.walk(fn))
    args = fn.args.posonlyargs + fn.args.args
    if not args or not inputs or not any(isinstance(n, ast.For) for n in nodes):
        return False
    # The loop itself can copy each input to a new job.
    before: list[ast.AST] = []
    for stmt in fn.body:
        if isinstance(stmt, ast.For):
            break
        before.extend(ast.walk(stmt))
    if _nested_writes(before, inputs):
        return False
    receiver = args[0].arg
    counts = binding_counts(nodes)
    aliases = _table_aliases(nodes, factory, receiver, inputs, counts)
    for loop in _recursive_sites(fn, inputs):
        if not isinstance(loop, ast.For) or not isinstance(loop.iter, ast.Call):
            continue
        match loop.target, _item_mapping(loop.iter, factory.item_readers):
            case (
                ast.Tuple(elts=[ast.Name(id=key), ast.Name(id=item)]),
                ast.Name(id=part),
            ) if key != item and part in inputs and counts[part] == 1:
                pass
            case _:
                continue
        calls = set()
        safe_lookup = all_registered
        for child in loop.body:
            match child:
                case ast.Assign(
                    targets=[ast.Name(id=handler)],
                    value=ast.Subscript(value=ast.Name(id=alias), slice=ast.Name(id=index)),
                ) if alias in aliases and index == key and counts[handler] == 1:
                    if not safe_lookup:
                        break
                    calls.add(handler)
                case ast.If(
                    test=ast.Compare(
                        left=ast.Name(id=checked),
                        ops=[ast.NotIn()],
                        comparators=[ast.Name(id=guard)],
                    ),
                    body=[ast.Continue()],
                    orelse=[],
                ) if checked == key and guard in aliases:
                    safe_lookup = True
                    continue
                case ast.If(
                    test=ast.Compare(ops=[ast.Is()], comparators=[ast.Constant(value=None)]),
                    orelse=[],
                ) if calls and not any(
                    isinstance(n, (ast.Return, ast.Raise, ast.Continue, ast.Break))
                    for n in ast.walk(child)
                ):
                    # A nested dispatch can build the handler's receiver lazily.
                    continue
                case _:
                    if _calls_handler(child, calls, None, item):
                        return True
                    break
    return False


def _nested_values(nodes: list[ast.AST], value: str) -> set[str]:
    parts = {value}
    for node in nodes:
        match node:
            case ast.For(iter=ast.Name(id=name), target=ast.Name(id=part)) if name == value:
                parts.add(part)
            case ast.For(
                iter=ast.Call(func=ast.Name(id="enumerate"), args=[ast.Name(id=name)]),
                target=ast.Tuple(elts=[_, ast.Name(id=part)]),
            ) if name == value:
                parts.add(part)
    return parts


def _calls_entry(
    fn: ast.FunctionDef, entry: str, mapping: str, factory: _Factory, *, all_registered: bool
) -> bool:
    params = fn.args.posonlyargs + fn.args.args
    if not params or _nested_writes(list(ast.walk(fn)), {mapping}):
        return False
    methods = [m for m in factory.methods if m.name == entry]
    calls = [
        n
        for n in _recursive_sites(fn, set())
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == entry
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == params[0].arg
    ]
    if len(methods) != 1 or len(calls) != 1:
        return False
    # The copied job can call the same entry with an explicit replacement mapping.
    method, call = methods[0], calls[0]
    return _arguments(method, call, bound=True) is not None and _iterates_handlers(
        method,
        list(ast.walk(method)),
        factory,
        [factory.constructor] if factory.constructor else [],
        call,
        multiple=False,
        all_registered=all_registered,
    )


def _copies_fields(fn: ast.FunctionDef, receiver: str, changes: str, mapping: str) -> bool:
    """An update dictionary may fill missing constructor fields from the original job."""
    reads: set[ast.Name] = set()
    aliases: set[str] = set()
    copied = False
    unpacked = False
    for stmt in fn.body:
        match stmt:
            case ast.Assign(
                targets=[ast.Name(id=local)],
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name() as options, attr="setdefault"),
                    args=[
                        ast.Constant(value=key),
                        ast.Attribute(value=ast.Name(id=obj), attr=name),
                    ],
                    keywords=[],
                ),
            ) if key == name == mapping and obj == receiver:
                reads.add(options)
                aliases.add(local)
            case ast.For(
                target=ast.Tuple(elts=[ast.Name(id=attr), ast.Name(id=key)]),
                body=[
                    ast.If(
                        test=ast.Compare(
                            left=ast.Name(id=checked),
                            ops=[ast.NotIn()],
                            comparators=[ast.Name() as options],
                        ),
                        body=[
                            ast.Assign(
                                targets=[
                                    ast.Subscript(
                                        value=ast.Name() as target, slice=ast.Name(id=name)
                                    )
                                ],
                                value=ast.Call(
                                    func=ast.Name(id="getattr"),
                                    args=[ast.Name(id=obj), ast.Name(id=field)],
                                    keywords=[],
                                ),
                            )
                        ],
                        orelse=[],
                    )
                ],
                orelse=[],
            ) if (
                key == checked == name
                and obj == receiver
                and field == attr
                and options.id == target.id == changes
            ):
                reads.update((options, target))
                copied = True
            case ast.Return(
                value=ast.Call(
                    args=[], keywords=[ast.keyword(arg=None, value=ast.Name() as kwargs)]
                )
            ) if kwargs.id == changes:
                reads.add(kwargs)
                unpacked = True
    return (
        copied
        and unpacked
        and not _nested_writes(list(ast.walk(fn)), aliases)
        and all(
            node in reads
            for node in ast.walk(fn)
            if isinstance(node, ast.Name) and node.id == changes
        )
    )


def _constructs_copy(
    factory: _Factory, fn: ast.FunctionDef, owner: ast.Call, value: str, *, table_only: bool = False
) -> bool:
    """Follow a nested input only when the new job keeps the other constructor fields."""
    params = fn.args.posonlyargs + fn.args.args
    nodes = list(ast.walk(fn))
    counts = binding_counts(nodes)
    last = fn.body[-1]
    if (
        not params
        or fn.decorator_list
        or counts[params[0].arg] != 1
        or not isinstance(last, ast.Return)
        or not isinstance(last.value, ast.Call)
        or any(isinstance(n, ast.Return) and n is not last for n in nodes)
        or owner.args
        or not owner.keywords
        or (
            len(owner.keywords) > 1
            and (
                not table_only
                or not fn.args.kwarg
                or any(
                    k.arg in {None, factory.field, owner.keywords[0].arg}
                    for k in owner.keywords[1:]
                )
            )
        )
        or not isinstance((option := owner.keywords[0]).value, ast.Name)
        or option.value.id != value
    ):
        return False
    receiver = params[0].arg
    call = last.value
    ctor = _alias_resolver(nodes, counts)(call.func)
    if isinstance(ctor, ast.IfExp) and fn.args.kwarg:
        match ctor.orelse:
            case ast.Call(
                keywords=[
                    ast.keyword(
                        arg="default",
                        value=ast.Attribute(value=ast.Name(id=obj), attr="__class__"),
                    )
                ]
            ) if obj == receiver:
                pass
            case _:
                return False
        ctor = ctor.body
    if not (
        isinstance(ctor, ast.Attribute)
        and ctor.attr == "__class__"
        and isinstance(ctor.value, ast.Name)
        and ctor.value.id == receiver
    ):
        return False
    if fn.args.kwarg:
        mapping = _input_field(factory, [])
        return bool(
            mapping
            and option.arg == mapping
            and len(params) == 1
            and not fn.args.kwonlyargs
            and _copies_fields(fn, receiver, fn.args.kwarg.arg, mapping)
        )
    constructor = factory.constructor
    if not isinstance(constructor, ast.FunctionDef) or not (
        mapping := _input_field(factory, [constructor])
    ):
        return False
    passed = _arguments(fn, owner, bound=True)
    fields = _arguments(constructor, call, bound=True)
    if not passed or not fields or not factory.forwarded <= fields.keys():
        return False
    nested = fields.pop(mapping)
    return (
        isinstance(nested, ast.Name)
        and counts[nested.id] == 1
        and passed.get(nested.id) is option.value
        and not _nested_writes(nodes, {nested.id})
        and all(
            isinstance(arg, ast.Attribute)
            and isinstance(arg.value, ast.Name)
            and arg.value.id == receiver
            and arg.attr == name
            for name, arg in fields.items()
        )
    )


def _recursive_factory(
    factory: _Factory,
    entry: str,
    handlers: list[ast.FunctionDef | ast.AsyncFunctionDef | None],
    protected: set[str],
    *,
    all_registered: bool,
) -> bool | None:
    """None means no re-entry. A second table loop alone cannot establish a callback receiver."""
    if (
        not factory.class_field
        or len(handlers) != 1
        or not isinstance(handler := handlers[0], ast.FunctionDef)
    ):
        return None
    args = handler.args.posonlyargs + handler.args.args
    if len(args) < 2:
        return None
    receiver, value = args[0].arg, args[1].arg
    nodes = list(ast.walk(handler))
    # The outer function name is bound in the module. Its input can
    # legitimately use the same name inside the function.
    bindings = binding_counts(nodes[1:])
    if bindings[receiver] != 1 or bindings[value] != 1:
        return None
    parts = _nested_values(nodes, value)
    mapping = _input_field(factory, [factory.constructor] if factory.constructor else [])
    if _nested_writes(nodes, parts | {mapping}):
        return None
    resolve = _alias_resolver(nodes, bindings)
    methods = factory.methods
    for node in _recursive_sites(handler, parts, _iteration_filter(handler)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = resolve(node.func.value)
        matches = [m for m in methods if m.name == node.func.attr]
        if len(matches) != 1:
            continue
        if isinstance(owner, ast.Name) and owner.id == receiver:
            bound = _bound_fields(matches[0], node.args, node.keywords)
            nested = {name for name, arg in bound.items() if arg in parts}
            if _table_loop(matches[0], factory, nested, all_registered=all_registered):
                protected.add(node.func.attr)
                return False
        # The handler may copy the job with a nested input and invoke a
        # method on that copy which calls the original entry again.
        elif (
            isinstance(owner, ast.Call)
            and isinstance(owner.func, ast.Attribute)
            and isinstance(owner.func.value, ast.Name)
            and owner.func.value.id == receiver
            and any(
                m.name == owner.func.attr and _constructs_copy(factory, m, owner, value)
                for m in methods
            )
            and _calls_entry(matches[0], entry, mapping, factory, all_registered=all_registered)
        ):
            protected.update((owner.func.attr, node.func.attr))
            return True
    return None

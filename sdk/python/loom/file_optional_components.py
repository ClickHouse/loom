"""Follow an optional component from a Python parser to a byte-producing method."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Mapping
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom.file_class_operands import _barriers
from loom.file_intent import paired_locations
from loom.file_keyed_records import private, private_member, replacements
from loom.file_local_calls import probes
from loom.file_lookups import _assigned, _body, _function
from loom.file_scoped_pairs import indexed_class, indexed_method
from loom.file_selection import _locations
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _attr, _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_MARK = r"(question mark|hash sign|number sign)"
_TARGET = r"(?:request )?(target|path|url)"
_AT_END = re.compile(
    rf"(?:even )?with no (?:parameters|params|values),? "
    rf"(?:i|we) (?:get|see) a {_MARK} at the end of (?:my|our|the) {_TARGET}"
)
_TRAILING = re.compile(
    rf"a trailing {_MARK} (?:survives|remains|appears) in (?:my|our|the) {_TARGET} "
    r"(?:even )?with no (?:parameters|params|values)"
)
_PARSE = re.compile(
    r"(?:how|where) does (?:the parser|parsing) (?:tell|distinguish|differentiate) "
    r"an empty (query|fragment) from (?:an? )?(?:absent|missing|omitted) (one|query|fragment)"
)
_ENCODE = re.compile(
    r"(?:how|where) does (?:that|this|the) (?:difference|distinction) (?:affect|change) "
    rf"the bytes (?:sent|used|returned) (?:as|for) the {_TARGET}"
)


def _constructor(
    catalog: FileCatalog, caller: _Declaration, names: Iterable[str]
) -> _Declaration | None:
    owner = indexed_class(catalog, caller.qualified.split("::")[1])
    if (
        not owner
        or indexed_method(owner, caller.name, catalog._owners.get(caller.name, ())) != caller
    ):
        return None
    if any(
        name != caller.name and indexed_method(owner, name, catalog._owners[name]) for name in names
    ):
        return owner
    return None


def _probe(catalog: FileCatalog) -> Link | None:
    # Group the potential consumers once, before pairing constructors with parsers.
    methods: dict[str, set[str]] = {}
    for name, group in catalog._owners.items():
        if name != "__init__":
            for row in group:
                if row.kind in ("method", "function"):
                    methods.setdefault(row.qualified.rpartition("::")[0], set()).add(name)

    def allowed(caller: _Declaration) -> bool:
        if caller.name != "__init__":
            return False
        names = methods.get(caller.qualified.rpartition("::")[0])
        return bool(names and _constructor(catalog, caller, names))

    return next(
        probes(
            catalog,
            caller_ok=allowed,
            scope="method",
            target_name=lambda n: "parse" in n and not private(n),
        ),
        None,
    )


def _link(
    catalog: FileCatalog, local_calls: tuple[Link, ...] = ()
) -> tuple[Link, _Declaration] | None:
    candidates = [
        link
        for link in catalog._links or local_calls
        if link.kind == "calls"
        and link.caller.name == "__init__"
        and link.caller.qualified.count("::") == 2
        and link.target.kind == "function"
        and link.target.qualified.count("::") == 1
        and "parse" in link.target.name
        and catalog._owners.get(link.target.name) == (link.target,)
        and link.caller.path != link.target.path
    ]
    if len(candidates) != 1:
        return None
    link = candidates[0]
    caller, target = link.caller, link.target
    files = {m.path for m in catalog._modules}
    owner = _constructor(catalog, caller, catalog._owners)
    if (
        not owner
        or private(target.name)
        or target.qualified != target.path[:-3].replace("/", ".") + "::" + target.name
        or not _module_path(target.path, files)
        or not _module_path(caller.path, files)
    ):
        return None
    return link, owner


def paths(
    catalog: FileCatalog, query: str, sites: frozenset[tuple[Link, str]] | None = None
) -> tuple[str, ...] | None:
    if "empty " not in query.lower() or not (pair := paired_locations(query)):
        return None
    report = _AT_END.fullmatch(pair.report.lower()) or _TRAILING.fullmatch(pair.report.lower())
    if not report or not all(m.path.endswith(".py") for m in catalog._modules):
        return None
    for reverse in (False, True):
        a, b = (pair.second, pair.first) if reverse else (pair.first, pair.second)
        parser, consumer = _PARSE.fullmatch(a.lower()), _ENCODE.fullmatch(b.lower())
        if not parser or not consumer:
            continue
        field = "query" if report[1] == "question mark" else "fragment"
        if parser[1] != field or parser[2] not in ("one", field) or report[2] != consumer[1]:
            return ()
        if sites is None:
            if catalog._links_omitted:
                if not (link := _probe(catalog)):
                    return ()
            elif pairing := _link(catalog):
                link, _ = pairing
            else:
                return ()
        else:
            matches = {candidate for candidate, key in sites if key == field}
            if len(matches) != 1:
                return ()
            link = matches.pop()
        result = (link.target.path, link.caller.path)
        return _locations(query, result[::-1] if reverse else result)
    return None


def _rejects(steps: list[ast.stmt], *names: str) -> bool:
    """A guard can reject one of the values before it reaches the consumer."""
    for step in steps:
        if (
            isinstance(step, ast.Assert)
            and isinstance(step.test, ast.Constant)
            and not step.test.value
        ):
            return True
        for node in ast.walk(step):
            if not isinstance(node, (ast.If, ast.Assert)):
                continue
            if not any(_name(term) in names for term in ast.walk(node.test)):
                continue
            if isinstance(node, ast.Assert) or any(
                isinstance(n, (ast.Raise, ast.Assert)) for n in ast.walk(node)
            ):
                return True
    return False


def _shadows_builtin(
    fn: ast.FunctionDef, module: Mapping[str, int], redirected: frozenset[str]
) -> bool:
    """The parser and its caller both rely on built-in conversions and type checks."""
    used = {
        node.id
        for node in ast.walk(fn)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id in {"dict", "str", "bytes", "isinstance"}
    }
    if not used:
        return False
    # A bare local annotation can also hide a built-in throughout a function.
    local = _bindings(fn)
    return any(local[name] or module[name] or name in redirected for name in used)


def _stored(fn: ast.FunctionDef, parser: ast.FunctionDef) -> str:
    """Require the direct result of the imported parser in the constructor."""
    args = [a.arg for a in fn.args.args]
    names = _bindings(fn, namespace_only=True)
    body = _body(fn)
    if (
        len(args) < 2
        or not body
        or names[parser.name]
        or names["self"] != 1
        or names[args[1]] != 1
        or _rejects(body[:-1], args[1])
        or _barriers(body[:-1]).intersection(body[:-1])
        or any(
            isinstance(node, ast.Return)
            or isinstance(node, ast.AnnAssign)
            and _name(node.target) == parser.name
            for node in ast.walk(fn)
        )
    ):
        return ""
    step = body[-1]
    if isinstance(step, ast.If):
        match step.test, step.body:
            case ast.Call(ast.Name("isinstance"), [ast.Name(param), ast.Name("str")], []), [
                choice
            ] if param == args[1]:
                step = choice
            case _:
                return ""
    match step:
        case ast.Assign([target], ast.Call(ast.Name(callee), [ast.Name(arg)], keywords)) if (
            callee == parser.name and arg == args[1]
        ):
            # A default lookup does not establish that the caller supplied options.
            if bool(keywords) != bool(parser.args.kwarg):
                return ""
            if keywords and not (
                len(keywords) == 1
                and keywords[0].arg is None
                and fn.args.kwarg
                and _name(keywords[0].value) == fn.args.kwarg.arg
                and names[fn.args.kwarg.arg] == 1
            ):
                return ""
            return _attr(target)
    return ""


def _write(fn: ast.FunctionDef, receiver: str) -> str:
    """The delimiter and the component must reach the same encoded value."""
    if len(fn.args.args) != 1 or fn.args.kwonlyargs or fn.args.kwarg or fn.args.vararg:
        return ""
    match _body(fn):
        case [
            ast.Assign([ast.Name(local)], base),
            ast.If(
                ast.Compare(ast.Attribute(source, field), [ast.IsNot()], [ast.Constant(None)]),
                [
                    ast.AugAssign(
                        ast.Name(output),
                        ast.Add(),
                        ast.BinOp(ast.Constant(mark), ast.Add(), ast.Attribute(read, attr)),
                    )
                ],
                [],
            ),
            ast.Return(ast.Call(ast.Attribute(ast.Name(value), "encode"), args, [])),
        ]:
            if (
                isinstance(base, ast.BoolOp)
                and isinstance(base.op, ast.Or)
                and len(base.values) == 2
                and isinstance(base.values[1], ast.Constant)
                and isinstance(base.values[1].value, str)
            ):
                base = base.values[0]
            if (
                local == output == value
                and local != "self"
                and isinstance(base, ast.Attribute)
                and base.attr == "path"
                and _attr(base.value) == _attr(source) == _attr(read) == receiver
                and field == attr
                and (field, mark) in (("query", "?"), ("fragment", "#"))
                and (
                    not args
                    or len(args) == 1
                    and isinstance(args[0], ast.Constant)
                    and args[0].value in ("ascii", "utf-8")
                )
            ):
                return field
    return ""


def _option_keys(
    steps: list[ast.stmt],
    mapping: str,
    initial: set[str],
) -> dict[str, int]:
    """Record the first possible introduction of each literal key."""
    keys = dict.fromkeys(initial, 0)
    for step in steps:
        for node in ast.walk(step):
            if (
                isinstance(node, ast.Subscript)
                and isinstance(node.ctx, ast.Store)
                and _name(node.value) == mapping
                and isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            ):
                key = node.slice.value
                keys[key] = min(keys.get(key, node.lineno), node.lineno)
    return keys


def _compares_key(test: ast.expr, key: str) -> bool:
    # Using the key to choose a validator is not a comparison of the key itself.
    return any(
        isinstance(term, ast.Compare)
        and (_name(term.left) == key or any(_name(n) == key for n in term.comparators))
        for term in ast.walk(test)
    )


def _nested_key_guard(step: ast.If | ast.Assert, key: str) -> bool:
    if isinstance(step, ast.Assert) or not any(
        isinstance(node, (ast.Raise, ast.Assert))
        for branch in (*step.body, *step.orelse)
        if not isinstance(branch, (ast.Raise, ast.Assert))
        for node in ast.walk(branch)
    ):
        return False
    return any(
        isinstance(node, (ast.If, ast.Assert)) and _compares_key(node.test, key)
        for node in ast.walk(step)
    )


def _option_loop(loop: ast.For, mapping: str) -> tuple[str, str]:
    """Identify the key and optional value in direct dictionary iteration."""
    if _name(loop.iter) == mapping:
        return _name(loop.target), ""
    match loop.iter:
        case ast.Call(ast.Attribute(ast.Name(receiver), method), [], []) if receiver == mapping:
            pass
        case ast.Call(ast.Attribute(ast.Name("dict"), method), [ast.Name(receiver)], []) if (
            receiver == mapping
        ):
            pass
        case _:
            return "", ""
    if method == "keys":
        return _name(loop.target), ""
    target = loop.target
    if method == "items" and isinstance(target, (ast.Tuple, ast.List)) and len(target.elts) == 2:
        return _name(target.elts[0]), _name(target.elts[1])
    return "", ""


def _key_rejected(loop: ast.For, mapping: str, keys: Mapping[str, int]) -> bool:
    """A loop can reject any option that reaches it, including one set by the caller."""
    key, _ = _option_loop(loop, mapping)
    if not key:
        # The iteration refers to the mapping but its guards cannot be resolved.
        return any(isinstance(n, (ast.Raise, ast.Assert)) for n in ast.walk(loop))
    supplied = {name for name, line in keys.items() if line <= loop.lineno}
    for step in loop.body:
        if not isinstance(step, (ast.If, ast.Assert)):
            continue
        # A value check can quote the key in the exception without rejecting it.
        if _nested_key_guard(step, key):
            return True
        test = step.test
        negated = False
        while isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            negated = not negated
            test = test.operand
        match test:
            case ast.Compare(ast.Name(name), [ast.In() | ast.NotIn() as op], [values]) if (
                name == key
            ):
                if isinstance(values, ast.Constant) and isinstance(values.value, str):
                    # Parentheses around one string do not form a tuple.
                    literals = {option for option in supplied if option in values.value}
                elif isinstance(values, (ast.Dict, ast.List, ast.Set, ast.Tuple)):
                    items = values.keys if isinstance(values, ast.Dict) else values.elts
                    if not all(isinstance(v, ast.Constant) for v in items):
                        return True
                    literals = {
                        v.value
                        for v in items
                        if isinstance(v, ast.Constant) and isinstance(v.value, str)
                    }
                else:
                    continue
            case ast.Compare(
                ast.Constant(str() as part), [ast.In() | ast.NotIn() as op], [ast.Name(name)]
            ) if name == key:
                literals = {option for option in supplied if part in option}
            case ast.Compare(
                ast.Name(name), [ast.Eq() | ast.NotEq() as op], [ast.Constant(str() as value)]
            ) | ast.Compare(
                ast.Constant(str() as value), [ast.Eq() | ast.NotEq() as op], [ast.Name(name)]
            ) if name == key:
                literals = {value}
            case _:
                if isinstance(step, ast.Assert) or (
                    _compares_key(test, key)
                    and any(
                        isinstance(n, (ast.Raise, ast.Assert)) for n in (*step.body, *step.orelse)
                    )
                ):
                    return True
                continue
        yes = not supplied.isdisjoint(literals)
        no = not supplied.issubset(literals)
        if negated != isinstance(op, (ast.NotEq, ast.NotIn)):
            yes, no = no, yes
        if isinstance(step, ast.Assert):
            if no:
                return True
        elif (yes and any(isinstance(n, (ast.Raise, ast.Assert)) for n in step.body)) or (
            no and any(isinstance(n, (ast.Raise, ast.Assert)) for n in step.orelse)
        ):
            return True
    return False


def _rejects_options(node: ast.AST, mapping: str, keys: Mapping[str, int]) -> bool:
    # A direct raise rejects the mapping. A nested loop may instead check types.
    if not isinstance(node, (ast.If, ast.Assert, ast.For, ast.While)):
        return False
    term = node.iter if isinstance(node, ast.For) else node.test
    if not any(_name(n) == mapping for n in ast.walk(term)):
        return False
    if isinstance(node, ast.For):
        # The key check evaluates assertions in the loop body against the supplied keys.
        return (
            _key_rejected(node, mapping, keys)
            or any(isinstance(child, ast.Raise) for child in node.body)
            or any(isinstance(child, (ast.Raise, ast.Assert)) for child in node.orelse)
        )
    return isinstance(node, ast.Assert) or any(
        isinstance(child, (ast.Raise, ast.Assert)) for child in (*node.body, *node.orelse)
    )


def _changes(
    steps: list[ast.stmt],
    mapping: str,
    field: str,
    writes: Mapping[str, int],
    *,
    known: bool = True,
) -> bool:
    """Check the path where the component is supplied without other options."""
    captured: set[str] = set()
    pending: list[ast.AST] = list(steps)
    while pending:
        node = pending.pop()
        match node:
            case (
                ast.Assign(value=ast.Name(alias))
                | ast.AnnAssign(value=ast.Name(alias))
                | ast.NamedExpr(value=ast.Name(alias))
            ) if alias == mapping:
                # Mutation through another reference cannot be excluded.
                return True
            case (
                ast.Assign([ast.Name(local)], lookup)
                | ast.AnnAssign(ast.Name(local), _, lookup)
                | ast.NamedExpr(ast.Name(local), lookup)
            ):
                match lookup:
                    case (
                        ast.Call(
                            ast.Attribute(ast.Name(receiver), "get" | "__getitem__"),
                            [ast.Constant(key), *_],
                            _,
                        )
                        | ast.Call(
                            ast.Attribute(ast.Name("dict"), "get" | "__getitem__"),
                            [ast.Name(receiver), ast.Constant(key), *_],
                            _,
                        )
                        | ast.Subscript(ast.Name(receiver), ast.Constant(key))
                    ) if receiver == mapping and key == field:
                        captured.add(local)
            case ast.If(
                ast.Compare(ast.Constant(str() as key), [ast.In()], [ast.Name(receiver)]), _, other
            ) if known and receiver == mapping and (key not in writes or writes[key] > node.lineno):
                if any(isinstance(stmt, ast.Assert) for stmt in other) or _barriers(
                    other
                ).intersection(other):
                    return True
                pending.extend(other)
                continue
            case _ if _rejects_options(node, mapping, writes):
                return True
            case ast.Subscript(ast.Name(receiver), index, ast.Store() | ast.Del()) if (
                receiver == mapping
            ):
                if not isinstance(index, ast.Constant) or index.value == field:
                    return True
            case ast.Call(ast.Attribute(ast.Name(receiver), method), args, _) if (
                receiver == mapping or receiver == "dict" and args and _name(args[0]) == mapping
            ):
                # The unbound method takes the mapping as its first argument.
                if receiver != mapping:
                    args = args[1:]
                if method in {
                    "clear",
                    "popitem",
                    "update",
                    "__init__",
                    "__ior__",
                    "setdefault",
                    "__setitem__",
                }:
                    return True
                if method in {"pop", "__delitem__"} and (
                    not args or not isinstance(args[0], ast.Constant) or args[0].value == field
                ):
                    return True
            case ast.For() if all(pair := _option_loop(node, mapping)):
                key, value = pair
                # A byte value may be decoded back into its own slot.
                for step in node.body:
                    match step:
                        case ast.If(
                            ast.Call(
                                ast.Name("isinstance"), [ast.Name(test), ast.Name("bytes")], []
                            ),
                            [
                                ast.Assign(
                                    [ast.Subscript(ast.Name(dest), ast.Name(dest_key))],
                                    ast.Call(
                                        ast.Attribute(ast.Name(source), "decode"),
                                        [ast.Constant(str())],
                                        [],
                                    ),
                                )
                            ],
                            [],
                        ) if test == source == value and mapping == dest and key == dest_key:
                            continue
                        case _:
                            pending.append(step)
                pending.extend(node.orelse)
                continue
        pending.extend(ast.iter_child_nodes(node))
    return bool(captured) and _rejects(steps, *captured)


def _fallback(steps: list[ast.stmt], lookup: int, source: str, field: str) -> bool:
    """A literal default cannot turn a missing component into a present value."""
    # The mapping must precede the lookup. Guards can still block the return afterward.
    for step in steps[:lookup]:
        name, value = _assigned(step)
        if name != source or value is None:
            continue
        if isinstance(value, ast.Dict):
            entries = [
                (k.value, v)
                for k, v in zip(value.keys, value.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
            if len(entries) != len(value.keys):
                return False
        elif isinstance(value, ast.Call) and _name(value.func) == "dict":
            entries = [(k.arg, k.value) for k in value.keywords if k.arg is not None]
            if value.args or len(entries) != len(value.keywords):
                return False
        elif isinstance(value, (ast.Call, ast.Attribute, ast.Subscript, ast.Name)):
            # A computed mapping can have other keys. Do not prune a guarded write.
            return not _changes(
                steps, source, field, _option_keys(steps, source, {field}), known=False
            )
        else:
            return False
        defaults = dict(entries)
        if len(defaults) != len(entries) or field not in defaults:
            return False
        default = defaults[field]
        if (isinstance(default, ast.Constant) and default.value is not None) or isinstance(
            default, (ast.List, ast.Tuple, ast.Set, ast.Dict, ast.JoinedStr)
        ):
            return False
        return not _changes(steps, source, field, _option_keys(steps, source, set(defaults)))
    return False


def _input(
    fn: ast.FunctionDef,
    field: str,
    before: list[ast.stmt],
    names: Mapping[str, int],
    caller: ast.FunctionDef,
) -> bool:
    init = caller.args
    parameter = fn.args.args[0].arg
    positional = parameter == field
    # Only strings reach a conditional store. A positional None cannot take that path.
    if positional and isinstance(_body(caller)[-1], ast.If):
        return False
    if not fn.args.kwarg:
        return positional
    if not init.kwarg or names[fn.args.kwarg.arg] != 1:
        return False
    if not positional and field in {a.arg for a in (*init.args, *init.kwonlyargs)}:
        return False
    setup = _body(caller)[:-1]
    sent = _option_keys(setup, init.kwarg.arg, set() if positional else {field})
    # A positional argument cannot also be supplied through a keyword mapping.
    if parameter in sent:
        return False
    steps = _body(fn)[:-1]
    received = _option_keys(steps, fn.args.kwarg.arg, set(sent))
    # A change after conversion can still affect a guard before the return.
    if _changes(setup, init.kwarg.arg, field, sent) or _changes(
        steps, fn.args.kwarg.arg, field, received
    ):
        return False
    if positional:
        return True
    # A mapping lookup must distinguish an empty value from a missing one.
    for i, step in enumerate(before):
        name, value = _assigned(step)
        if name != field:
            continue
        match value:
            case ast.Call(
                ast.Attribute(ast.Name(options), "get"),
                [ast.Constant(key), ast.Subscript(ast.Name(source), ast.Constant(index))],
                [],
            ):
                return (
                    options == fn.args.kwarg.arg
                    and key == index == field
                    and names[source] == 1
                    and source != options
                    and _fallback(steps, i, source, field)
                )
    return False


class _Module(NamedTuple):
    tree: ast.Module
    names: Mapping[str, int]
    redirected: frozenset[str]
    changed: set[tuple[str, str]]


def _slot(module: _Module, constructor: str, call: ast.Call, field: str) -> str:
    """Only direct arguments to a named tuple give a known field order."""
    if any(isinstance(a, ast.Starred) for a in call.args):
        return ""
    cls = next(
        (c for c in module.tree.body if isinstance(c, ast.ClassDef) and c.name == constructor), None
    )
    if not cls or cls.decorator_list or cls.keywords or bool(getattr(cls, "type_params", ())):
        return ""
    match cls.bases:
        case [ast.Name("NamedTuple")]:
            base = "NamedTuple"
            imported = any(
                isinstance(n, ast.ImportFrom)
                and n.module == "typing"
                and not n.level
                and any(a.name == base and not a.asname for a in n.names)
                for n in module.tree.body
            )
        case [ast.Attribute(ast.Name("typing"), "NamedTuple")]:
            base = "typing"
            imported = any(
                isinstance(n, ast.Import) and any(a.name == base and not a.asname for a in n.names)
                for n in module.tree.body
            )
        case _:
            return ""
    if not imported or module.names[base] != 1 or base in module.redirected:
        return ""
    fields = []
    required = set()
    for step in cls.body:
        match step:
            case ast.AnnAssign(ast.Name(name), _, default, 1) if (
                name not in fields and not name.startswith("_")
            ):
                fields.append(name)
                if default is None:
                    required.add(name)
            case (
                ast.FunctionDef()
                | ast.AsyncFunctionDef()
                | ast.Pass()
                | ast.Expr(ast.Constant(str()))
            ):
                continue
            case _:
                # Conditional declarations can shift every later positional argument.
                return ""
    if "path" not in fields or len(call.args) > len(fields):
        return ""
    slots = dict(zip(fields, call.args, strict=False))
    for keyword in call.keywords:
        if keyword.arg not in fields or not keyword.arg or keyword.arg in slots:
            return ""
        slots[keyword.arg] = keyword.value
    return _name(slots[field]) if field in slots and required.issubset(slots) else ""


def _preserved(fn: ast.FunctionDef, field: str, module: _Module, caller: ast.FunctionDef) -> bool:
    """Find a None-preserving conversion in the matching result slot."""
    body = _body(fn)
    if not body or fn.decorator_list or not isinstance(body[-1], ast.Return):
        return False
    result = body[-1].value
    if (
        not isinstance(result, ast.Call)
        or fn.args.posonlyargs
        or len(fn.args.args) != 1
        or fn.args.kwonlyargs
        or fn.args.vararg
        or not (constructor := _name(result.func))
        or module.names[constructor] != 1
        or constructor in module.redirected
        or (constructor, field) in module.changed
        or (constructor, "path") in module.changed
        or any(
            isinstance(n, (ast.Yield, ast.YieldFrom))
            or isinstance(n, ast.AnnAssign)
            and _name(n.target) == constructor
            or isinstance(n, ast.Return)
            and n is not body[-1]
            for n in ast.walk(fn)
        )
        or _barriers(body[:-1]).intersection(body[:-1])
    ):
        return False
    names = _bindings(fn, namespace_only=True)
    if names[field] != 1 or names[constructor]:
        return False
    slot = _slot(module, constructor, result, field)
    if not slot or names[slot] != 1 or _rejects(body[:-1], field, slot):
        return False
    for i, step in enumerate(body[:-1]):
        name, expr = _assigned(step)
        if name != slot:
            continue
        match expr:
            case ast.IfExp(
                ast.Compare(ast.Name(check), [ast.Is()], [ast.Constant(None)]),
                ast.Constant(None),
                ast.Call(ast.Name(), [ast.Name(arg)], _),
            ):
                return check == arg == field and _input(fn, field, body[:i], names, caller)
    return False


def sites(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    local_calls: tuple[Link, ...] = (),
) -> frozenset[tuple[Link, str]]:
    if not sources or not (pairing := _link(catalog, local_calls)):
        return frozenset()
    link, owner = pairing
    a, b = link.caller, link.target
    paths = (a.path, b.path)
    try:
        for path in paths:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return frozenset()
    origin, target = trees[a.path], trees[b.path]
    bindings = cache(_bindings)
    start = _bindings(origin, namespace_only=True)
    module = _Module(
        target,
        _bindings(target, namespace_only=True),
        _scope(target).redirected,
        replacements(target),
    )
    redirected = _scope(origin).redirected
    changed = replacements(origin)
    if (
        start[owner.name] != 1
        or (owner.name, a.name) in changed
        or start[b.name] != 1
        or module.names[b.name] != 1
        or start["*"]
        or module.names["*"]
        or start["property"]
        or not _direct_import(origin, link, sources)
        or not (member := _member(origin, owner, a, bindings=bindings))
        or not (parser := _function(catalog, target, b.path, b.name))
        or any(getattr(node, "type_params", ()) for node in (*member, parser))
        or not redirected.isdisjoint((owner.name, a.name, b.name, "property"))
        or b.name in module.redirected
        or _shadows_builtin(member[1], start, redirected)
        or _shadows_builtin(parser, module.names, module.redirected)
        or not (receiver := _stored(member[1], parser))
        # A property setter can discard the parsed component during assignment.
        or _bindings(member[0], namespace_only=True)[receiver]
        or (owner.name, receiver) in changed
    ):
        return frozenset()
    fields = set()
    for fn in member[0].body:
        if (
            isinstance(fn, ast.FunctionDef)
            and not getattr(fn, "type_params", ())
            and fn.name not in redirected
            and not private_member(owner.name, fn.name)
            and (owner.name, fn.name) not in changed
            and (field := _write(fn, receiver))
            and (row := indexed_method(owner, fn.name, catalog._owners.get(fn.name, ())))
            and _member(origin, owner, row, bindings=bindings, allow_property=True)
        ):
            fields.add(field)
    return frozenset(
        (link, field) for field in fields if _preserved(parser, field, module, member[1])
    )

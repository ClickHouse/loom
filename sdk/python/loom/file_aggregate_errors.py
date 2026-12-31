"""Connect a collection passed to a callable with failures raised after its loop."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import file_subjects
from loom.file_intent import paired_locations
from loom.file_lookups import _body, _params
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_validators import _attr, _bindings, _digest, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_REPORT = re.compile(
    r"(?i:(?:i|we) (?:pass(?:ed)?|give|gave|supply|supplied|provide[ds]?|send|sent) "
    r"(?:(?:some|several|multiple|many|two|three|a list of) )?)([a-z]+s) "
    r"(?:to|into) (?:(?:a|an|the|my) )?([A-Z]\w*)"
)
_GROUP = re.compile(
    r"(?i:where|how) (?:does )?(it|[A-Z]\w*) "
    r"(?:wire|group|combine|connect|compose|chain|join|bundle|link)s? "
    r"(?:them|(?:(?:its|the|these|those|my) )?([a-z]+s))(?: together| up)?"
)
_COLLECT = re.compile(
    r"(?i:where|how) (?:does )?(?:the )?([A-Z]\w*)(?: ([a-z]+))? "
    r"(?:collect|combine|merge|aggregate|group|gather|bundle|wrap)s? "
    r"(?:(?:their|the|all) )?(?:errors|failures|exceptions) "
    r"(?:into|as|in) (?:one|a single|an?) (?:exception|error)"
)


class Site(NamedTuple):
    source: file_subjects._Construction
    collection: bytes
    base: bytes


def _request(query: str) -> tuple[str, str, bytes, bytes] | None:
    pair = paired_locations(query)
    if not pair or _OTHER_INTENT.search(query):
        return None
    group, collect = _GROUP.fullmatch(pair.first), _COLLECT.fullmatch(pair.second)
    if not group or not collect:
        return None
    owner, items = group.groups()
    if pair.report:
        report = _REPORT.fullmatch(pair.report)
        if not report or owner not in ("it", report[2]) or (items and items != report[1]):
            return None
        items, owner = report.groups()
    if owner == "it" or owner == collect[1] or not items:
        return None
    return owner, collect[1], _digest(items), _digest(collect[2]) if collect[2] else b""


def _candidates(
    catalog: FileCatalog,
) -> list[tuple[file_subjects._Construction, list[_Declaration]]]:
    methods = {r.qualified.rpartition("::")[0] for r in catalog._owners.get("__call__", ())}
    methods.intersection_update(
        r.qualified.rpartition("::")[0] for r in catalog._owners.get("__init__", ())
    )
    return file_subjects._candidates(catalog, lambda link: link.target.qualified in methods)


def can_locate(catalog: FileCatalog, query: str) -> bool:
    if not catalog._links or not (request := _request(query)):
        return False
    return any(
        (owner.name, link.target.name) == request[:2]
        and _locations(query, (owner.path, link.target.path))
        for (owner, link), _ in _candidates(catalog)
    )


def _receiver(nodes: list[ast.AST], method: str) -> bool:
    # The receiver must not escape or mask the method that constructs the group.
    # Explicit attribute hooks can also access the collection through a proxy.
    receivers = set()
    for node in nodes:
        if isinstance(node, ast.Attribute):
            if node.attr in {
                "__dict__",
                "__getattr__",
                "__getattribute__",
                "__setattr__",
                "__delattr__",
            }:
                return False
            if _attr(node) == method and not isinstance(node.ctx, ast.Load):
                return False
            receivers.add(node.value)
    return all(_name(n) != "self" or n in receivers for n in nodes)


def _receives(init: ast.FunctionDef, field: str, hidden: set[str], method: str) -> bool:
    """Trace the collection to a constructor argument without other uses or writes."""
    nodes = list(ast.walk(init))
    if sum(_attr(n) == field for n in nodes) != 1 or not _receiver(nodes, method):
        return False
    args = {a.arg for a in ast.iter_child_nodes(init.args) if isinstance(a, ast.arg)} - {"self"}
    bound = _bindings(init)
    if bound["self"] != 1 or "__init__" in hidden or bool(getattr(init, "type_params", ())):
        return False
    for stmt in _body(init):
        match stmt:
            case ast.Assign([target], value) | ast.AnnAssign(target, _, value) if (
                _attr(target) == field
            ):
                if isinstance(value, ast.Call):
                    convert = _name(value.func)
                    if not (
                        len(value.args) == 1
                        and (
                            (
                                _attr(value.func)
                                and all(
                                    k.arg and isinstance(k.value, ast.Constant)
                                    for k in value.keywords
                                )
                            )
                            or (
                                convert in ("list", "tuple")
                                and convert not in hidden
                                and not bound[convert]
                                and not value.keywords
                            )
                        )
                    ):
                        return False
                    value = value.args[0]
                if not value or (arg := _name(value)) not in args or field in args and arg != field:
                    return False
                # Spreading a keyword mapping would invoke its keys.
                if init.args.kwarg and arg == init.args.kwarg.arg:
                    return False
                # The original parameter can also be retained on a matching field.
                allowed = {value}
                for other in _body(init):
                    match other:
                        case ast.Assign([target], ast.Name() as original) | ast.AnnAssign(
                            target, _, ast.Name() as original
                        ):
                            if _attr(target) == original.id == arg:
                                allowed.add(original)
                stores = [n for n in nodes if _attr(n) == arg and isinstance(n, ast.Attribute)]
                return (
                    len(stores) <= 1
                    and all(isinstance(n.ctx, ast.Store) for n in stores)
                    and bound[arg] == 1 + len(stores)
                    and all(_name(n) != arg or n in allowed for n in nodes)
                )
    return False


def _queue(init: ast.FunctionDef, spread: bool, hidden: frozenset[str]) -> str:
    """A spread sequence binds to varargs, a plain sequence to one positional parameter."""
    args = init.args
    if args.kwarg or args.kwonlyargs or spread != bool(args.vararg):
        return ""
    if len(args.args) != (1 if spread else 2):
        return ""
    param = args.vararg.arg if args.vararg else args.args[1].arg
    match _body(init):
        case [ast.Assign([target], value)] | [ast.AnnAssign(target, _, value)]:
            match value:
                case ast.Call(ast.Name(kind), [arg], []) if (
                    kind in ("list", "tuple") and kind not in hidden and kind != param
                ):
                    value = arg
            if param != "self" and param == _name(value):
                return _attr(target)
    return ""


def _appends(stmt: ast.stmt, caught: str, dest: str, hidden: set[str]) -> bool:
    match stmt:
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(local), action), [value], [])):
            if local != dest or action not in ("append", "extend"):
                return False
            if isinstance(value, ast.Attribute):
                return _name(value.value) == caught
            return action == "append" and _name(value) == caught
        case ast.If() if proof := file_subjects._collection(stmt):
            kind, local, obj = proof
            return (local, obj) == (dest, caught) and hidden.isdisjoint((kind, "isinstance"))
    return False


def _details(fn: ast.FunctionDef, stmt: ast.stmt, caught: str, kw: ast.keyword) -> bool:
    """An exception can also carry details merged into a separate mapping."""
    match stmt:
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(meta), "update"), [value], [])) if (
            kw.arg is None
            and _name(kw.value) == meta
            and isinstance(value, ast.Attribute)
            and _name(value.value) == caught
        ):
            for init in _body(fn)[:2]:
                match init:
                    case ast.Assign([t], ast.Dict([], [])) | ast.AnnAssign(t, _, ast.Dict([], [])):
                        return _name(t) == meta
    return False


def _collects(
    fn: ast.FunctionDef, queue: str, module: frozenset[str], parameters: set[str]
) -> bool:
    lists, steps = file_subjects._after_setup(fn)
    params = _params(fn)
    if not queue or not params or len(lists) != 1 or len(steps) not in (2, 3):
        return False
    if len(steps) == 3 and not isinstance(steps[-1], ast.Return):
        return False
    dest = lists.pop()
    match steps[:2]:
        case [
            ast.For(
                ast.Name(item),
                source,
                [
                    ast.Try(
                        [ast.Expr(ast.Call(ast.Name(invoke), args, []))],
                        [ast.ExceptHandler(ast.Name(kind), str() as caught, handler)],
                        [],
                        [],
                    )
                ],
                [],
            ),
            ast.If(ast.Name(test), [ast.Raise(ast.Call(ast.Name(error), [arg], kwargs), None)], []),
        ] if (
            _attr(source) == queue
            and item == invoke
            and test == dest == _name(arg)
            and all(_name(a) in params[1:] for a in args)
        ):
            bound = _bindings(fn)
            if (
                kind in parameters
                or error in parameters
                or bound[kind]
                or bound[error]
                or any(bound[name] != 1 for name in (*params, item, caught, dest))
            ):
                return False
            if len(handler) != 1 + len(kwargs) or len(_body(fn)) != len(steps) + len(handler):
                return False
            if kwargs and (len(kwargs) != 1 or not _details(fn, handler[0], caught, kwargs[0])):
                return False
            return _appends(handler[-1], caught, dest, bound.keys() | module | parameters)
    return False


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Site, ...]:
    if not sources or not catalog._links or "__call__" not in catalog._owners:
        return ()
    found = []
    for check in file_subjects.constructors(
        sources, trees, _candidates(catalog), allow_property=True
    ):
        owner, link = check.source
        args = check.fn.args
        if len(args.args) != 1 or args.vararg or args.kwarg or args.kwonlyargs:
            continue
        match _body(check.fn):
            case [ast.Return(ast.Call(ast.Name(name), [argument], []))] if name == link.target.name:
                spread = isinstance(argument, ast.Starred)
                field = _attr(argument.value if isinstance(argument, ast.Starred) else argument)
            case _:
                continue
        init = catalog._matches(owner.name + ".__init__")
        if (
            not field
            or len(init) != 1
            or init[0].qualified != owner.qualified + "::__init__"
            or init[0].path != owner.path
            or init[0].kind not in ("method", "function")
            or init[0].tier != "treesitter"
            or (check.fn.decorator_list and "property" in check.hidden)
        ):
            continue
        caller = _member(trees[owner.path], owner, init[0])
        methods = {fn.name: (cls, fn) for cls, fn in check.members}
        if not caller or "__init__" not in methods or "__call__" not in methods:
            continue
        cls, call = methods["__call__"]
        receiver, ctor = methods["__init__"]
        queue = _queue(ctor, spread, check.module | file_subjects._type_parameters(receiver, ctor))
        parameters = file_subjects._type_parameters(cls, call)
        if _receives(caller[1], field, check.hidden, check.fn.name) and _collects(
            call, queue, check.module, parameters
        ):
            found.append(Site(check.source, _digest(field), file_subjects._base(cls, catalog)))
    return tuple(found)


def paths(query: str, evidence: tuple[Site, ...]) -> tuple[str, ...]:
    if not (request := _request(query)):
        return ()
    owner, target, items, base = request
    for (caller, link), collection, parent in evidence:
        if (caller.name, link.target.name, collection) == (owner, target, items) and (
            not base or base == parent
        ):
            return _locations(query, (caller.path, link.target.path))
    return ()

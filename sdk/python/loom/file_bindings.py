"""Resolve an imported check between dynamic attribute lookup and later use."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations
from loom.file_links import Link
from loom.file_lookups import _body, _function, _params
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors
from loom.file_validators import _attr, _bindings, _imported, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_REPORT = re.compile(
    r"(?:my|the|an?) ([a-z]+) ([a-z]+) (?:points|refers) to (?:an? |the )?"
    r"(?:string|numeric|non-callable) (?:attribute|property) (?:on|of) (?:my |the )?([a-z]+)"
)
_STEPS = re.compile(
    r"(?:where|how) does binding (?:look up|resolve|find) (?:the |a )?named ([a-z]+),? "
    r"and (?:which|what) (?:helper|function) rejects (?:it|that value|the attribute)"
    r"(?: before (?:use|it runs|(?:i|we) ([a-z]+)(?: anything)?))?"
)
_EXAMPLE = re.compile(
    r"(?:my|the|an?) (?P<receiver>[a-z_]\w*) (?:has|defines|holds) (?:an? |the )?"
    r"(?:string|numeric|non-callable)(?: (?:attribute|property|value))? "
    r"(?:named|called) (?P<name>[a-z_]\w*) and (?:an?|the) "
    r"(?P<owner>[a-z_]\w*) (?P<base>[a-z_]\w*) (?:with|using) "
    r"(?P<keyword>[a-z_]\w*) *= *(?P<quote>['\"])(?-i:(?P=name))(?P=quote)",
    re.I,
)
_LOOKUP = re.compile(
    r"(?:which|what) (?:file|module|method) (?:looks up|resolves|finds) "
    r"(?:that|the|this) (?:name|attribute|property) (?:during|at) binding",
    re.I,
)
_ERROR = re.compile(
    r"(?:which|what) (?:file|module|function|helper) raises (?-i:(TypeError|ValueError))"
    r"(?: (?:because|if|when) (?:it|(?:the|that) (?:result|value|attribute)) "
    r"(?:isn't|is not) callable)?",
    re.I,
)


def _candidates(catalog: FileCatalog) -> list[Link]:
    return [
        link
        for link in catalog._links
        if link.kind == "calls"
        and link.caller.name.lstrip("_").startswith("bind_to_")
        and link.caller.path.endswith(".py")
        and link.target.path.endswith(".py")
        and link.caller.qualified.count("::") == 2
        and link.target.qualified.count("::") == 1
        and link.caller.path.rpartition("/")[0] == link.target.path.rpartition("/")[0]
    ]


def binding_request(catalog: FileCatalog, query: str) -> tuple[Link, bytes] | None:
    if (
        not catalog._links
        or len(query) > 256
        or "binding" not in query.lower()
        or _OTHER_INTENT.search(query)
        or not (pair := paired_locations(query))
    ):
        return None
    if example := _EXAMPLE.fullmatch(pair.report):
        if not _LOOKUP.fullmatch(pair.first) or not (error := _ERROR.fullmatch(pair.second)):
            return None
        name, receiver = example["owner"], example["receiver"].lower()
        key = _key(example["base"].lower(), example["keyword"], error[1])
    elif (
        not _ordered_anchors(query)
        and (report := _REPORT.fullmatch(pair.report.lower()))
        and (steps := _STEPS.fullmatch(f"{pair.first} and {pair.second}".lower()))
    ):
        name, receiver = report[1].capitalize(), report[3]
        if when := steps[2]:
            action = {"dump": "serialize", "load": "deserialize"}.get(when, when)
            if steps[1] != action.removesuffix("e") + "er":
                return None
        key = _key(report[2], steps[1])
    else:
        return None
    if len(catalog._owners.get(name, ())) != 1:
        return None
    candidates = [
        e
        for e in _candidates(catalog)
        if e.caller.qualified.rsplit("::", 2)[1] == name
        and e.caller.name.strip("_") == "bind_to_" + receiver
    ]
    if len(candidates) == 1:
        return candidates[0], key
    return None


def _exception(fn: ast.FunctionDef) -> str:
    match _body(fn):
        case [
            ast.If(
                test=ast.UnaryOp(ast.Not(), ast.Call(ast.Name("callable"), [ast.Name(arg)], [])),
                body=[ast.Raise(ast.Call(ast.Name(error), _, _), None)],
                orelse=[],
            ),
            ast.Return(ast.Name(result)),
        ]:
            if (
                error in ("TypeError", "ValueError")
                and arg == result
                and _params(fn) == (arg,)
                and arg not in ("callable", "TypeError", "ValueError")
            ):
                return error
    return ""


def _consumer(owner: ast.ClassDef, stem: str, field: str) -> ast.FunctionDef | None:
    for member in owner.body:
        if (
            not isinstance(member, ast.FunctionDef)
            or member.name.strip("_") != stem
            or member.decorator_list
            or _bindings(owner)[member.name] != 1
        ):
            continue
        body = _body(member)
        positional = member.args.posonlyargs or member.args.args
        if not body or not positional or positional[0].arg != "self":
            continue
        match body[0]:
            case ast.If(
                test=ast.Compare(attr, [ast.IsNot()], [ast.Constant(None)]), body=[stmt], orelse=[]
            ) if _attr(attr) == field:
                first = stmt
            case first:
                pass
        if (
            isinstance(first, ast.Return)
            and isinstance(first.value, ast.Call)
            and _attr(first.value.func) == field
        ):
            return member
    return None


class _Role(NamedTuple):
    name: str
    lookup: str
    stored: str
    consumer: ast.FunctionDef


def _role(step: ast.stmt, owner: ast.ClassDef, arg: str, alias: str, helper: str) -> _Role | None:
    match step:
        case ast.If(
            test=test,
            body=[
                ast.Assign(
                    targets=[field],
                    value=ast.Call(
                        ast.Attribute(ast.Name(module), called),
                        [ast.Call(ast.Name("getattr"), [ast.Name(parent), attr], [])],
                        [],
                    ),
                )
            ],
            orelse=[],
        ):
            if (
                (module, called, parent) != (alias, helper, arg)
                or not _attr(test)
                or _attr(attr) != _attr(test)
            ):
                return None
            stored = _attr(field)
            stem = stored.strip("_").removesuffix("_method")
            if (
                stem.isalpha()
                and stored.strip("_") + "_name" == _attr(attr)
                and (consumer := _consumer(owner, stem, stored))
            ):
                return _Role(stem.removesuffix("e") + "er", _attr(attr), stored, consumer)
    return None


def _key(*parts: str) -> bytes:
    return sha256("\0".join(parts).encode()).digest()


def _declared(catalog: FileCatalog, cls: _Declaration, fn: ast.FunctionDef) -> bool:
    rows = [
        row
        for row in catalog._owners.get(fn.name, ())
        if row.path == cls.path and row.qualified == cls.qualified + "::" + fn.name
    ]
    return (
        len(rows) == 1
        and rows[0].kind in ("function", "method")
        and (rows[0].start, rows[0].end) == (fn.lineno, fn.end_lineno)
    )


def _arguments(
    catalog: FileCatalog, cls: _Declaration, owner: ast.ClassDef, binder: str, roles: list[_Role]
) -> set[str]:
    """Only a direct parameter store can connect a caller's literal to getattr."""
    init = next(
        (m for m in owner.body if isinstance(m, ast.FunctionDef) and m.name == "__init__"), None
    )
    if (
        not init
        or init.decorator_list
        or _bindings(owner)[init.name] != 1
        or not _declared(catalog, cls, init)
        or not init.args.args
        or init.args.args[0].arg != "self"
        or init.args.posonlyargs
        or len(init.body) > 32
    ):
        return set()
    params = {a.arg for a in (*init.args.args[1:], *init.args.kwonlyargs)}
    options = init.args.kwarg
    assignments = {}
    initialized: Counter[str] = Counter()
    for step in _body(init):
        match step:
            case ast.Assign([ast.Attribute(ast.Name("self"), field)], value):
                if isinstance(value, ast.Name) and value.id in params:
                    assignments[field] = value.id
                elif not isinstance(value, ast.Constant):
                    return set()
                initialized[field] += 1
                continue
            case ast.Assign([ast.Subscript(ast.Name(name), ast.Constant(str()))], _) if (
                options and name == options.arg
            ):
                pass
            case ast.Expr(
                ast.Call(ast.Attribute(ast.Call(ast.Name("super"), [], []), "__init__"))
            ) if not assignments:
                pass
            case _:
                return set()
        # Option setup may inspect parameters but must leave the instance alone.
        if any(
            _name(n) == "self" or isinstance(n, (ast.NamedExpr, ast.Yield, ast.YieldFrom))
            for n in ast.walk(step)
        ):
            return set()
    if not assignments:
        return set()
    # Assigning self.name leaves a parameter named name unchanged.
    local = _bindings(init) - initialized
    writes: Counter[str] = Counter()
    calls: Counter[str] = Counter()
    for node in ast.walk(owner):
        match node:
            case ast.Call(ast.Name("setattr" | "delattr"), [ast.Name("self"), *_]):
                return set()
            case ast.Attribute(ast.Name("self"), field, ast.Store() | ast.Del()):
                writes[field] += 1
            case ast.Call(ast.Attribute(ast.Name("self"), field)):
                calls[field] += 1
    if writes[binder]:
        return set()
    reached = Counter(assignments.get(role.lookup) for role in roles)
    return {
        keyword
        for role in roles
        if (keyword := assignments.get(role.lookup))
        and reached[keyword] == 1
        and local[keyword] == local["self"] == 1
        and writes[role.lookup] == 1
        and writes[role.stored] == initialized[role.stored] + 1
        and not writes[role.consumer.name]
        and calls[role.stored] == 1
        and _declared(catalog, cls, role.consumer)
    }


def _replaced(tree: ast.Module, owner: ast.ClassDef, alias: str, helper: str) -> bool:
    """An import and a declaration no longer identify a method after a patch."""
    methods = {m.name for m in owner.body if isinstance(m, ast.FunctionDef)}
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(ast.Name(receiver), field, ast.Store() | ast.Del()):
                pass
            case ast.Call(ast.Name("setattr" | "delattr"), [ast.Name(receiver), key, *_]):
                if receiver not in (owner.name, alias):
                    continue
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    return True
                field = key.value
            case _:
                continue
        if (receiver == owner.name and field in methods) or (receiver == alias and field == helper):
            return True
    return False


def _proof(
    catalog: FileCatalog, link: Link, left: ast.Module, right: ast.Module
) -> frozenset[bytes]:
    entry, target = link.caller, link.target
    cls = catalog._owners.get(entry.qualified.split("::")[1], ())
    if (
        len(cls) != 1
        or cls[0].kind != "class"
        or cls[0].path != entry.path
        or cls[0].qualified != entry.qualified.rpartition("::")[0]
        or not (pair := _member(left, cls[0], entry))
    ):
        return frozenset()
    owner, fn = pair
    alias = target.path.rsplit("/", 1)[-1][:-3]
    helper = _function(catalog, right, target.path, target.name)
    args = _params(fn)
    if (
        len(args) < 2
        or len(owner.bases) != 1
        or not _imported(left, owner.name, alias, ("getattr",), target.path)
        or set(args) & {alias, "getattr"}
        or not helper
        or (helper.lineno, helper.end_lineno) != (target.start, target.end)
        or not (error := _exception(helper))
        or _replaced(left, owner, alias, target.name)
    ):
        return frozenset()
    names = _bindings(right)
    if names[target.name] != 1 or any(
        names[x] for x in ("callable", "TypeError", "ValueError", "*")
    ):
        return frozenset()
    roles = []
    steps = _body(fn)
    if len(steps) > 8 or len(owner.body) > 128:
        return frozenset()
    for i, step in enumerate(steps):
        role = _role(step, owner, args[-1], alias, target.name)
        if not role:
            # A conventional super call may complete initialization.
            if i != len(steps) - 1:
                return frozenset()
            match step:
                case ast.Expr(
                    ast.Call(ast.Attribute(ast.Call(ast.Name("super"), [], []), action), params, [])
                ) if action == fn.name and tuple(map(_name, params)) == args[1:]:
                    break
            return frozenset()
        roles.append(role)
    if roles and (base := _name(owner.bases[0])):
        names = Counter(role.name for role in roles)
        keys = {_key(base.lower(), name) for name in names if names[name] == 1}
        keys.update(
            _key(base.lower(), arg, error)
            for arg in _arguments(catalog, cls[0], owner, fn.name, roles)
        )
        return frozenset(keys)
    return frozenset()


def _initializer(link: Link) -> str:
    return link.target.path.rpartition("/")[0] + "/__init__.py"


def _visible(link: Link, sources: Mapping[str, str], trees: dict[str, ast.Module]) -> bool:
    path = link.target.path
    if path[:-3] + "/__init__.py" in sources:
        return False
    # An explicit package export wins over the sibling module of the same name.
    if (parent := _initializer(link)) in sources:
        names = _bindings(trees[parent])
        if any(names[n] for n in (path.rsplit("/", 1)[-1][:-3], "*", "__getattr__")):
            return False
    return True


def binding_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[Link, frozenset[bytes]]:
    if not sources:
        return {}
    links = _candidates(catalog)
    paths = {d.path for e in links for d in (e.caller, e.target)}
    paths.update(_initializer(e) for e in links if _initializer(e) in sources)
    if (
        not 0 < len(links) <= 16
        or not paths <= sources.keys()
        or sum(len(sources[p]) for p in paths) > 512 * 1024
    ):
        return {}
    try:
        for p in paths:
            if p not in trees:
                trees[p] = ast.parse(sources[p])
    except (ValueError, SyntaxError, OverflowError, RecursionError):
        return {}
    return {
        e: proof
        for e in links
        if _visible(e, sources, trees)
        and (proof := _proof(catalog, e, trees[e.caller.path], trees[e.target.path]))
    }


def binding_paths(
    catalog: FileCatalog, query: str, sites: Mapping[Link, frozenset[bytes]]
) -> tuple[str, ...]:
    if sites and (request := binding_request(catalog, query)):
        link, key = request
        if (binding := sites.get(link)) and key in binding:
            return _locations(query, (link.caller.path, link.target.path))
    return ()

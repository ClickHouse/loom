"""Resolve an imported check between dynamic attribute lookup and later use."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_links import Link
from loom.file_lookups import _body, _function, _params
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors
from loom.file_validators import _attr, _bindings, _imported, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_REPORT = re.compile(
    r"(?:my|the|an?) ([a-z]+) ([a-z]+) (?:points|refers) to (?:an? |the )?"
    r"(?:string|numeric|non-callable) (?:attribute|property) (?:on|of) (?:my |the )?([a-z]+)"
)
_STEPS = re.compile(
    r"(?:where|how) does binding (?:look up|resolve|find) (?:the |a )?named ([a-z]+),? "
    r"and (?:which|what) (?:helper|function) rejects (?:it|that value|the attribute)"
    r"(?: before (?:use|it runs|(?:i|we) ([a-z]+)(?: anything)?))?"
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


def binding_request(catalog: FileCatalog, query: str) -> tuple[Link, str, str] | None:
    if not catalog._links or len(query) > 256 or "binding" not in query.lower():
        return None
    parts = sentences(query)
    if (
        len(parts) != 2
        or parts[0].asked
        or _ordered_anchors(query)
        or _OTHER_INTENT.search(query)
        or not (report := _REPORT.fullmatch(parts[0].lower))
        or not (steps := _STEPS.fullmatch(parts[1].action.lower()))
    ):
        return None
    name = report[1].capitalize()
    if len(catalog._owners.get(name, ())) != 1:
        return None
    candidates = [
        e
        for e in _candidates(catalog)
        if e.caller.qualified.rsplit("::", 2)[1] == name
        and e.caller.name.strip("_") == "bind_to_" + report[3]
    ]
    when = steps[2]
    if when:
        action = {"dump": "serialize", "load": "deserialize"}.get(when, when)
        if steps[1] != action.removesuffix("e") + "er":
            return None
    if len(candidates) == 1:
        return candidates[0], report[2], steps[1]
    return None


def _checks(fn: ast.FunctionDef) -> bool:
    match _body(fn):
        case [
            ast.If(
                test=ast.UnaryOp(ast.Not(), ast.Call(ast.Name("callable"), [ast.Name(arg)], [])),
                body=[ast.Raise(ast.Call(ast.Name("TypeError" | "ValueError"), _, _), None)],
                orelse=[],
            ),
            ast.Return(ast.Name(result)),
        ]:
            return (
                arg == result
                and _params(fn) == (arg,)
                and arg not in ("callable", "TypeError", "ValueError")
            )
    return False


def _used(owner: ast.ClassDef, stem: str, field: str) -> bool:
    for member in owner.body:
        if (
            not isinstance(member, ast.FunctionDef)
            or member.name.strip("_") != stem
            or member.decorator_list
            or _bindings(owner)[member.name] != 1
        ):
            continue
        body = _body(member)
        if not body or not member.args.args or member.args.args[0].arg != "self":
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
            return True
    return False


def _role(step: ast.stmt, owner: ast.ClassDef, arg: str, alias: str, helper: str) -> str:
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
                return ""
            stored = _attr(field)
            stem = stored.strip("_").removesuffix("_method")
            if (
                stem.isalpha()
                and stored.strip("_") + "_name" == _attr(attr)
                and _used(owner, stem, stored)
            ):
                return stem.removesuffix("e") + "er"
    return ""


def _key(base: str, role: str) -> bytes:
    return sha256((base + "\0" + role).encode()).digest()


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
    if len(cls) != 1 or cls[0].path != entry.path or not (pair := _member(left, cls[0], entry)):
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
        or not _checks(helper)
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
        return frozenset(_key(base.lower(), role) for role in roles if roles.count(role) == 1)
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
        link, base, role = request
        if (binding := sites.get(link)) and _key(base, role) in binding:
            return _locations(query, (link.caller.path, link.target.path))
    return ()

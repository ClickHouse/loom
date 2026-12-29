"""Verify a factory's conditional choice of a constant for an unset field."""

from __future__ import annotations

import ast
import re
from collections.abc import Collection
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import _COMMAND, _REPORT_REQUEST
from loom.file_lookups import _assigned, _body
from loom.file_selection import _EXCLUSION
from loom.file_subjects import _scope
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from loom.file_catalog import FileCatalog, _Declaration


_FACTORY = re.compile(r"(?:create|build|make|new)_([a-z]{3,})")
_EFFECT = re.compile(
    r"(?:[Ww]hat|[Ww]hich) (?:condition|check|guard) (?:determines|controls|decides) "
    r"(?:if|whether) (?:the |an? )?(?:(?:current|existing|default) )?([a-z]+) "
    r"(?:(?:is|gets|will be) (?:set|changed|updated)|(?:changes|defaults)) "
    r"to ([A-Z][A-Z0-9_]*)[?.]?$"
)
_CONSTRUCTION = re.compile(
    r"(?:\b(?:creating|making|building|constructing) (?:a |an |the )?([a-z]+)|"
    r"\b([a-z]+) (?:creation|construction|factory))\b",
    re.I,
)


_ENABLED = re.compile(
    r"\b(?:enable[ds]?|turn(?:ed)? on) (?:the )?([a-z]{3,})\b|"
    r"\b((?!(?:have|has|had|already|just|now|also|turn|turned)\b)[a-z]{3,}) "
    r"(?:mode )?(?:is )?(?:on|active|enabled)\b",
    re.I,
)


class Default(NamedTuple):
    owner: str
    field: bytes
    flag: bytes
    constant: bytes


def _factories(catalog: FileCatalog) -> Iterator[tuple[str, _Declaration]]:
    for key, rows in catalog._owners.items():
        match = _FACTORY.fullmatch(key)
        if not match:
            continue
        for d in rows:
            if (
                d.kind == "function"
                and d.path.endswith(".py")
                and d.qualified == d.path[:-3].replace("/", ".") + "::" + key
            ):
                yield match[1], d


def _candidates(catalog: FileCatalog) -> list[tuple[str, _Declaration]]:
    entries = list(_factories(catalog))
    return entries if len({row.path for _, row in entries}) <= 64 else []


def paths(
    catalog: FileCatalog, query: str, sites: frozenset[Default] | None = None
) -> tuple[str, ...] | None:
    match = _EFFECT.search(query)
    if (
        not match
        or not query.isascii()
        or len(query) > 256
        or not catalog._modules
        or not all(m.path.endswith(".py") for m in catalog._modules)
    ):
        return None
    before = query[: match.start()]
    flags = _ENABLED.findall(before)
    owners = _CONSTRUCTION.findall(before)
    if (
        len(owners) != 1
        or len(flags) != 1
        or _EXCLUSION.search(query)
        or _REPORT_REQUEST.search(before)
        or _COMMAND.search(before)
        or "n't" in before.lower()
        or not re.fullmatch(r"[A-Za-z ,.'-]+", before)
        or re.search(
            r"\b(?:never|no|not|unless|except|or|and|what|how|which|when does|"
            r"where|why|off|disable\w*)\b",
            before,
            re.I,
        )
    ):
        return ()
    role = (owners[0][0] or owners[0][1]).lower()
    field, value = match.groups()
    candidates = [d for topic, d in _candidates(catalog) if topic == role]
    if len(candidates) != 1:
        return ()
    row = candidates[0]
    flag = (flags[0][0] or flags[0][1]).lower()
    if flag in (role, field) or not re.search(rf"\b{field}\b", before, re.I):
        return ()
    if (
        sites is not None
        and Default(row.qualified, _digest(field), _digest(flag), _digest(value)) not in sites
    ):
        return ()
    return (row.path,)


def _effect(node: ast.stmt, receiver: str, field: str, bound: Collection[str]) -> str:
    match node:
        case ast.Expr(ast.Call(ast.Attribute(ast.Name(owner), setter), [value], [])) if (
            owner == receiver and setter in {"set_" + field, "set" + field.capitalize()}
        ):
            pass
        case ast.Assign([ast.Attribute(ast.Name(owner), attr)], value) if (
            owner == receiver and attr == field
        ):
            pass
        case _:
            return ""
    match value:
        case ast.Attribute(ast.Name(module), constant) if module not in bound:
            return constant if constant.isupper() else ""
        case ast.Name(constant) if constant not in bound:
            return constant if constant.isupper() else ""
    return ""


def _supersedes(step: ast.stmt, field: str) -> bool:
    for node in ast.walk(step):
        if isinstance(node, (ast.Return, ast.Raise, ast.Yield, ast.YieldFrom)):
            return True
        if isinstance(node, ast.Attribute) and (
            node.attr
            in {
                "set_" + field,
                "set" + field.capitalize(),
                "__setattr__",
                "__delattr__",
                "__dict__",
            }
            or node.attr == field
            and not isinstance(node.ctx, ast.Load)
        ):
            return True
        if isinstance(node, ast.Name) and node.id in {"setattr", "delattr"}:
            return True
    return False


def _default(fn: ast.FunctionDef, role: str, owner: str) -> Default | None:
    match _body(fn):
        case [
            init,
            ast.If(ast.BoolOp(ast.And(), [test, empty]), [statement], []),
            *tail,
            ast.Return(ast.Name(output)),
        ]:
            pass
        case _:
            return None
    receiver, value = _assigned(init)
    if receiver != role or output != receiver or not isinstance(value, ast.Call):
        return None
    match test, empty:
        case ast.Attribute(ast.Name(config), flag), ast.UnaryOp(
            ast.Not(), ast.Attribute(ast.Name(obj), field)
        ) if obj == receiver:
            pass
        case _:
            return None
    if any(
        isinstance(node, (ast.Yield, ast.YieldFrom, ast.Global, ast.Nonlocal))
        for node in ast.walk(fn)
    ) or any(_supersedes(step, field) for step in tail):
        return None
    params = fn.args
    names = _bindings(fn, namespace_only=True)
    if (
        config not in {a.arg for a in (*params.posonlyargs, *params.args, *params.kwonlyargs)}
        or names[receiver] != 1
        or names[config] != 1
        or not (constant := _effect(statement, receiver, field, names))
    ):
        return None
    return Default(owner, _digest(field), _digest(flag), _digest(constant))


def defaults(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> frozenset[Default]:
    result = set()
    if not sources:
        return frozenset()
    by_name = {(d.path, d.name): (name, d) for name, d in _candidates(catalog)}
    targets = {path for path, _ in by_name}
    if not targets <= sources.keys():
        return frozenset()
    for path in targets:
        try:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            return frozenset()
        names = _bindings(trees[path], namespace_only=True)
        redirected = _scope(trees[path]).redirected
        for node in trees[path].body:
            if not isinstance(node, ast.FunctionDef) or (path, node.name) not in by_name:
                continue
            role, row = by_name[path, node.name]
            if (
                (path, node.lineno, node.end_lineno) == (row.path, row.start, row.end)
                and not node.decorator_list
                and node.name not in redirected
                and names[node.name] == 1
                and "*" not in names
                and (fact := _default(node, role, row.qualified))
            ):
                result.add(fact)
    return frozenset(result)

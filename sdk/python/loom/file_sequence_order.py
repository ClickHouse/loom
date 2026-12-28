"""Follow a list from a Python selection loop to a constructor that reverses it."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import class_role, paired_locations, sentences, simple_report
from loom.file_lookups import _body, _params
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_subjects import (
    Constructor,
    _candidates,
    _Construction,
    _Terms,
    _type_parameters,
    constructors,
)
from loom.file_validators import _attr, _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration


class _Input(NamedTuple):
    key: tuple[bytes, ...]
    literals: frozenset[bytes]
    listed: bool = False


class Site(NamedTuple):
    source: _Construction
    inputs: _Input
    operations: frozenset[bytes]


def _eligible(
    catalog: FileCatalog, terms: _Terms
) -> list[tuple[_Construction, list[_Declaration]]]:
    # A shared name can narrow the owners, but a sibling method with another
    # name can build the same pipeline. Check all plausible calls on each owner.
    owners = {
        site.owner.qualified
        for site, _ in _candidates(
            catalog,
            lambda link: not set(terms(link.caller.name)).isdisjoint(terms(link.target.name)),
        )
    }
    if not owners:
        return []
    return [
        (site, rows)
        for site, rows in _candidates(
            catalog,
            # The definition, list assignment, loop and result need separate lines.
            lambda link: (
                link.caller.end - link.caller.start >= 3
                and link.caller.qualified.rpartition("::")[0] in owners
            ),
        )
        if len(rows) >= 2 and any(row.name == "__init__" for row in rows)
    ]


def _consumer(check: Constructor, terms: _Terms) -> tuple[str, frozenset[bytes]] | None:
    for cls, init in check.members:
        if init.name != "__init__":
            continue
        match _body(init):
            case [ast.Assign([dest], ast.Call(ast.Name("list"), [inner], []))]:
                pass
            case _:
                return None
        match inner:
            case ast.Call(ast.Name("reversed"), [ast.Name(arg)], []):
                pass
            case _:
                return None
        field = _attr(dest)
        if (
            not field
            or _params(init) != ("self", arg)
            or {"list", "reversed"} & (check.module | {arg} | _type_parameters(cls, init))
        ):
            return None
        # No other statement may replace, alias or reorder the stored list.
        allowed = {dest} | {n.iter for n in ast.walk(cls) if isinstance(n, ast.For)}
        if any(_attr(n) == field and n not in allowed for n in ast.walk(cls)):
            return None
        operations: set[bytes] = set()
        for _, fn in check.members:
            match _body(fn):
                case [
                    ast.For(ast.Name(item), source, [ast.Assign([ast.Name(out)], call)], []),
                    ast.Return(ast.Name(result)),
                ] if (
                    fn.name != field
                    and _attr(source) == field
                    and _params(fn) == ("self", result)
                    and out == result
                    and item not in ("self", result)
                ):
                    match call:
                        case ast.Call(ast.Attribute(ast.Name(obj), op), [ast.Name(value)], []) if (
                            obj == item and value == result and op == fn.name
                        ):
                            operations.update(terms(op))
        return (arg, frozenset(operations)) if operations else None
    return None


def _appends(loop: ast.For, dest: str) -> bool:
    """Each appended item must come from the current input, including a registry lookup."""
    item = _name(loop.target)
    if not item or item in (dest, "self") or loop.orelse:
        return False
    steps = loop.body
    match steps:
        case [ast.Assign([ast.Name(name)], value), *rest] if name == item:
            # An item can be normalized by a chain of zero-argument calls.
            while isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute):
                if value.args or value.keywords:
                    return False
                value = value.func.value
            if _name(value) != item:
                return False
            steps = rest
    match steps:
        case [ast.Try(body, [ast.ExceptHandler(ast.Name(), None, [ast.Continue()])], [], [])]:
            steps = body
    match steps:
        case [*setup, ast.Expr(ast.Call(ast.Attribute(ast.Name(name), "append"), [made], []))] if (
            name == dest
        ):
            match setup, made:
                case [], ast.Call(ast.Name(factory), [ast.Name(key)], []):
                    return key == item and factory not in (item, dest)
                case [], ast.Call(ast.Subscript(ast.Name(table), ast.Name(key)), [], []):
                    return key == item and table not in (item, dest)
                case [
                    ast.Assign([ast.Name(factory)], ast.Subscript(ast.Name(table), ast.Name(key)))
                ], ast.Call(ast.Name(called), [], []):
                    return key == item and called == factory and not {table, factory} & {item, dest}
    return False


def _value(step: ast.stmt, field: str) -> ast.expr | None:
    match step:
        case ast.Return(value) if not field:
            return value
        case ast.Assign([result], value) if field and _attr(result) == field:
            return value
    return None


def _result(step: ast.stmt, dest: str, field: str, target: str, arg: str) -> bool:
    # Only follow tests whose outcome holds for every list of two or more items.
    while isinstance(step, ast.If):
        match step:
            case ast.If(
                ast.Compare(
                    ast.Call(ast.Name("len"), [ast.Name(name)], []), [op], [ast.Constant(n)]
                ),
                [yes],
                [no],
            ) if name == dest and type(n) is int:
                pass
            case _:
                return False
        match op, n:
            case ast.Eq(), (0 | 1):
                step, other = no, yes
            case (ast.Gt(), 1) | (ast.GtE(), 2):
                step, other = yes, no
            case _:
                return False
        match _value(other, field):
            case ast.Subscript(ast.Name(seq), ast.Constant(0)) if seq == dest:
                pass
            case ast.Call(ast.Name(fallback), [], []) if fallback != target:
                pass
            case ast.Constant(None):
                pass
            case _:
                return False
    call = _value(step, field)
    match call:
        case ast.Call(ast.Name(name), [ast.Name(value)], []):
            return name == target and value == dest
        case ast.Call(ast.Name(name), [], [ast.keyword(key, ast.Name(value))]):
            return name == target and value == dest and key == arg
    return False


def _key(text: str, terms: _Terms) -> tuple[bytes, ...]:
    # A dropped word, digit or punctuation mark can change a lookup key.
    parts = re.split("[ _-]", text)
    if not 2 <= len(parts) <= 4 or any(
        not re.fullmatch(r"[A-Z]?[a-z]+|[A-Z]+", part) for part in parts
    ):
        return ()
    # A camel-case split in one part must not compensate for a missing
    # term elsewhere in the key.
    words = tuple(terms(text))
    return words if len(words) == len(parts) else ()


def _initialized(cls: ast.ClassDef, field: str) -> bool:
    """A field already present on a fresh instance prevents the guarded build."""
    if field in _bindings(cls):
        return True
    for member in cls.body:
        if isinstance(member, ast.FunctionDef) and member.name == "__init__":
            # The receiver and its setters can have aliases.
            if any(
                _name(n) in {"setattr", "vars"}
                or isinstance(n, ast.Attribute)
                and n.attr in {"__setattr__", "__dict__", "setattr", "vars"}
                for n in ast.walk(member)
            ):
                return True
            annotations = {
                n.target
                for n in ast.walk(member)
                if isinstance(n, ast.AnnAssign) and n.value is None
            }
            if any(
                isinstance(n, ast.Attribute)
                and isinstance(n.ctx, ast.Store)
                and n not in annotations
                and n.attr == field
                for n in ast.walk(member)
            ):
                return True
    return False


def _inputs(check: Constructor, arg: str, terms: _Terms) -> _Input | None:
    steps = _body(check.fn)
    field = ""
    match steps:
        case [*setup, ast.Return(ast.Attribute(ast.Name("self"), result))]:
            field, steps = result, setup
            match setup:
                case [
                    ast.If(
                        ast.UnaryOp(
                            ast.Not(),
                            ast.Call(
                                ast.Name("hasattr"), [ast.Name("self"), ast.Constant(attr)], []
                            ),
                        ),
                        body,
                        [],
                    )
                ] if attr == result:
                    if _initialized(check.cls, result):
                        return None
                    steps = body
    match steps:
        case [first, *before, ast.For() as loop, last]:
            pass
        case _:
            return None
    match first:
        case ast.Assign([ast.Name(dest)], ast.List([])) | ast.AnnAssign(
            ast.Name(dest), _, ast.List([])
        ):
            pass
        case _:
            return None
    target = check.source.link.target.name
    if (
        check.bound["self"] != 1
        or check.bound[dest] != 1
        or {"len", "hasattr"} & check.hidden
        or not _appends(loop, dest)
        or not _result(last, dest, field, target, arg)
    ):
        return None
    match before:
        case []:
            source = loop.iter
        case [ast.Assign([ast.Name(name)], source)] if (
            name == _name(loop.iter) and check.bound[name] == 1
        ):
            pass
        case _:
            return None
    match source:
        case ast.Call(ast.Attribute(receiver, method), [ast.Constant(str() as key)], options) if (
            _attr(receiver) or _name(receiver) == "self"
        ) and all(k.arg and isinstance(k.value, ast.Constant) for k in options):
            if label := _key(key, terms):
                return _Input(
                    label, frozenset({_digest(key.casefold())}), method.split("_")[-1] == "list"
                )
        case ast.Attribute(ast.Name("self"), name):
            if label := _key(name, terms):
                # Treat a field as a sequence label. Only the final noun
                # may lose a plural suffix in a named request.
                attr = name.casefold()
                forms = {attr}
                if attr.endswith("s") and not attr.endswith("ss"):
                    forms.add(attr[:-1])
                return _Input(
                    label,
                    frozenset(
                        _digest(word.replace("_", sep)) for word in forms for sep in ("-", " ")
                    ),
                )
    return None


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module], terms: _Terms
) -> tuple[Site, ...]:
    if not sources or not catalog._links or not any("reversed" in s for s in sources.values()):
        return ()
    orders: dict[_Declaration, tuple[str, frozenset[bytes]] | None] = {}
    result = []
    for check in constructors(sources, trees, _eligible(catalog, terms)):
        target = check.source.link.target
        if target not in orders:
            orders[target] = _consumer(check, terms)
        order = orders[target]
        if order and (inputs := _inputs(check, order[0], terms)):
            result.append(Site(check.source, inputs, order[1]))
    return tuple(result)


class _Request(NamedTuple):
    owner: str
    target: str
    report: str
    action: bytes
    inputs: tuple[bytes, ...]
    listed: bool
    literal: bytes

    def matches(self, site: _Construction, terms: _Terms) -> bool:
        owner, link = site
        if self.target:
            return (
                self.owner == owner.name
                and self.target == link.target.name
                and self.action in terms(link.target.name)
            )
        if self.report and owner.name.lower() not in self.report.lower().split():
            return False
        return self.owner == owner.name.lower() or (
            bool(self.report) and self.owner in ("it", "caller", "client")
        )


_INPUT = r"([a-zA-Z]+(?:[ -][a-zA-Z]+){1,3})"
_BUILD = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:build|assemble|construct) (?:an? |the )?"
    rf"([a-z]+) (?:chain|list|sequence|pipeline) from (?:the )?{_INPUT}"
)
_REVERSE = re.compile(r"[Ww]here does it reverse (?:the|their|its) order")
_SELECT = re.compile(
    rf"[Ff]or (?:two|multiple|several) {_INPUT} (?:values|entries|items), "
    r"(?:[Ss]how(?: me)?|[Pp]oint me to|[Ff]ind|[Ll]ocate) (?:the )?"
    r"([a-z]+) (?:selection|construction|assembly) in ([A-Z][a-zA-Z]+)"
)
_ORDER = re.compile(
    r"(?:sets|determines|controls) (?:the )?(?:execution order|order (?:they run in|of execution))"
)


def _request(query: str, terms: _Terms) -> _Request | None:
    if len(query) > 256 or "order" not in query or _OTHER_INTENT.search(query):
        return None
    if pair := paired_locations(query):
        build = _BUILD.fullmatch(pair.first)
        if not build or not _REVERSE.fullmatch(pair.second):
            return None
        if pair.report and (
            not simple_report(pair.report.replace(", but ", " but "))
            or re.search(r"\b(?:not|never|instead|no|except)\b", pair.report, re.I)
        ):
            return None
        owner, action, inputs = build.groups()
        target, report = "", pair.report
    else:
        parts = sentences(query)
        if len(parts) != 1:
            return None
        first, _, second = parts[0].action.partition(" and ")
        select = _SELECT.fullmatch(first)
        role = class_role(second, shared_command=True)
        if not select or not role or not _ORDER.fullmatch(role.action):
            return None
        inputs, action, owner = select.groups()
        target, report = role.name, ""
    # A description can refer to listed values. A named key can never
    # borrow a missing component from the name of its accessor.
    listed = not target and inputs.startswith("listed ")
    if listed:
        inputs = inputs.removeprefix("listed ")
    if not (words := _key(inputs, terms)):
        return None
    return _Request(
        owner,
        target,
        report,
        next(terms(action), b""),
        words,
        listed,
        _digest(inputs.casefold()) if target else b"",
    )


def paths(
    catalog: FileCatalog, query: str, terms: _Terms, evidence: tuple[Site, ...] | None = None
) -> tuple[str, ...] | None:
    if not (request := _request(query, terms)) or any(
        not m.path.endswith(".py") for m in catalog._modules
    ):
        return None
    if evidence is None:
        for source, _ in _eligible(catalog, terms):
            if request.matches(source, terms):
                return _locations(query, (source.owner.path, source.link.target.path))
        return ()
    matches = [
        site.source
        for site in evidence
        if request.matches(site.source, terms)
        and request.inputs == site.inputs.key
        and (not request.literal or request.literal in site.inputs.literals)
        and (not request.listed or site.inputs.listed)
        and (request.target or request.action in site.operations)
    ]
    if len(matches) != 1:
        return ()
    # A matching method name cannot disambiguate two builders of the same sequence.
    owner, link = matches[0]
    if request.target and request.action not in terms(link.caller.name):
        return ()
    return _locations(query, (owner.path, link.target.path))

"""Verify that a returned property includes a decoder's final output and its error policy."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import file_subjects
from loom.file_call_values import question
from loom.file_intervals import _plain_fields
from loom.file_keyed_records import replacements
from loom.file_lookups import _body, _params
from loom.file_selection import _locations
from loom.file_string_parts import _writes
from loom.file_validators import _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_FINAL = re.compile(
    r"where is (?:the )?decoder['’]s (?:final output|remaining (?:output|characters)|last chunk) "
    r"(?:added|appended) to (?:the )?([a-z]+)"
)
_POLICY = re.compile(
    r"where is (?:its|the decoder['’]s) error (?:policy|handling|behavior) "
    r"(?:set|chosen|selected|configured)"
)
_REPORT = re.compile(
    r"(?:my|the|a) (?:buffered )?([a-z]+) (?:ends|stops) (?:halfway through|in the middle of) "
    r"an? (utf-?[0-9]+) character and (?:the|its) ([a-z]+) ends with a replacement character"
)
_TRUNCATED = re.compile(
    r"(?:a|an|the) (?:truncated|incomplete) (utf-?[0-9]+) character "
    r"(?:leaves|produces) a replacement character in (?:the )?([a-z]+)"
)


class Site(NamedTuple):
    owner: bytes
    result: bytes
    codec: bytes
    replaces: bool
    paths: tuple[str, str]


def _codec(value: str) -> bytes:
    normalized = re.fullmatch(r"utf[-_]?(8|16|32)", value.lower())
    return _digest("utf" + normalized[1] if normalized else value)


def paths(
    catalog: FileCatalog, query: str, evidence: tuple[Site, ...] | None = None
) -> tuple[str, ...] | None:
    if "decoder" not in query.lower() or not (pair := question(query)):
        return None
    final = _FINAL.fullmatch(pair.first.lower())
    if not final or not _POLICY.fullmatch(pair.second.lower()):
        return None
    if not catalog._links or not all(m.path.endswith(".py") for m in catalog._modules):
        return ()
    owner = codec = ""
    if pair.report:
        if report := _REPORT.fullmatch(pair.report.lower()):
            owner, codec, prop = report.groups()
        elif truncated := _TRUNCATED.fullmatch(pair.report.lower()):
            codec, prop = truncated.groups()
        else:
            return ()
        if prop != final[1] or codec.replace("-", "") not in ("utf8", "utf16", "utf32"):
            return ()
    # Count possible receivers before checking the supported syntax. An
    # unfamiliar constructor must not make a competing property unique.
    candidates = [
        (cls.path, link.target.path)
        for (cls, link), _ in _candidates(catalog)
        if link.caller.name == final[1] and (not owner or cls.name.lower() == owner)
    ]
    if len(candidates) != 1:
        return ()
    if evidence is None:
        return _locations(query, candidates[0])
    matches = [
        site
        for site in evidence
        if site.result == _digest(final[1]) and (not owner or site.owner == _digest(owner))
    ]
    if len(matches) != 1 or matches[0].paths != candidates[0]:
        return ()
    site = matches[0]
    if codec and (not site.replaces or site.codec != _codec(codec)):
        return ()
    return _locations(query, site.paths)


def _candidates(
    catalog: FileCatalog,
) -> list[tuple[file_subjects._Construction, list[_Declaration]]]:
    # An edge to a homonymous method on another class cannot establish the receiver.
    calls: dict[tuple[_Declaration, str, str], set[tuple[_Declaration, int, int]]] = {}
    for link in catalog._links:
        target = link.target
        if link.kind == "calls" and target.name in ("decode", "flush"):
            owner = target.qualified.rpartition("::")[0]
            key = link.caller, target.path, owner
            calls.setdefault(key, set()).add((target, target.start, target.end))
    if not calls:
        return []
    candidates = file_subjects._candidates(
        catalog, lambda edge: (edge.caller, edge.target.path, edge.target.qualified) in calls
    )

    def unique(row: _Declaration) -> bool:
        # Catalog equality omits line numbers. A second span with the same
        # qualified name could lend a method a different declaration's edge.
        return catalog._owners[row.name].count(row) == 1

    result = []
    for site, methods in candidates:
        caller, target = site.link.caller, site.link.target
        edges = calls[caller, target.path, target.qualified]
        linked = {m.name for m in methods if (m, m.start, m.end) in edges}
        if (
            linked == {"decode", "flush"}
            and unique(caller)
            and all(unique(m) for m in methods if m.name in ("__init__", "flush", "decode"))
        ):
            result.append((site, methods))
    return result


def _compatible(value: ast.expr | None, codec: str) -> bool:
    if isinstance(value, ast.Constant):
        return not value.value or (
            isinstance(value.value, str)
            and value.value.isascii()
            and _codec(value.value) == _codec(codec)
        )
    if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
        return _compatible(value.values[-1], codec) and isinstance(
            value.values[0], (ast.Name, ast.Attribute)
        )
    return False


def _getter(fn: ast.FunctionDef, codec: str, owner: ast.ClassDef) -> bool:
    """A getter can return a constant or the cached result of a fallback."""
    body = _body(fn)
    if not body or not isinstance(body[-1], ast.Return):
        return False
    value = body[-1].value
    if len(body) == 1:
        return _compatible(value, codec)
    match value:
        case ast.Attribute(ast.Name("self"), field):
            for method in owner.body:
                if (
                    isinstance(method, ast.FunctionDef)
                    and method.name == "__init__"
                    and ("self", field)
                    in replacements(ast.Module(body=method.body, type_ignores=[]))
                ):
                    return False
            writes = [
                node.value
                for node in ast.walk(fn)
                if isinstance(node, ast.Assign)
                and any(
                    isinstance(dest, ast.Attribute)
                    and _name(dest.value) == "self"
                    and dest.attr == field
                    for dest in node.targets
                )
            ]
            return len(writes) == 1 and _compatible(writes[0], codec)
    return False


def _can_fall_back(owner: ast.ClassDef, key: str, codec: str) -> bool:
    """Check positive evidence for a reported encoding separately from the call."""
    for stmt in owner.body:
        match stmt:
            case ast.FunctionDef(name=name) if name == key:
                if any(_name(d) == "property" for d in stmt.decorator_list) and _getter(
                    stmt, codec, owner
                ):
                    continue
                if any(
                    isinstance(d, ast.Attribute) and d.attr == "setter" and _name(d.value) == key
                    for d in stmt.decorator_list
                ):
                    continue
                return False
            case ast.Assign([ast.Name(name)], v) | ast.AnnAssign(ast.Name(name), _, v) if (
                name == key
            ):
                if v is not None and not _compatible(v, codec):
                    return False
            case ast.FunctionDef(name="__init__"):
                if ("self", key) in replacements(ast.Module(body=stmt.body, type_ignores=[])):
                    return False
            case _:
                if _bindings(ast.Module(body=[stmt], type_ignores=[]), namespace_only=True)[key]:
                    return False
    return True


def _encoding(
    expr: ast.expr, name: str, param: str, owner: ast.ClassDef
) -> tuple[str, bool] | None:
    match expr:
        case ast.Call(ast.Name(cls), [value], []) if cls == name:
            pass
        case ast.Call(ast.Name(cls), [], [ast.keyword(key, value)]) if cls == name and key == param:
            pass
        case _:
            return None
    match value:
        case ast.Constant(str() as codec):
            return codec, True
        case ast.Attribute(ast.Name("self"), key) if key == param:
            return "", False
        case ast.BoolOp(
            ast.Or(), [ast.Attribute(ast.Name("self"), key), ast.Constant(str() as codec)]
        ) if key == param:
            return codec, _can_fall_back(owner, key, codec) if codec.isascii() else False
    return None


def _assembled(expr: ast.expr | None, receiver: str, source: str, result: str) -> bool:
    match expr:
        case ast.BinOp(left, ast.Add(), right):
            pass
        case ast.Call(
            ast.Attribute(ast.Constant(""), "join"),
            [ast.List([left, right]) | ast.Tuple([left, right])],
            [],
        ):
            pass
        case _:
            return False
    match left, right:
        case (
            ast.Call(
                ast.Attribute(ast.Name(a), "decode"), [ast.Attribute(ast.Name("self"), field)], []
            ),
            ast.Call(ast.Attribute(ast.Name(b), "flush"), [], []),
        ):
            return a == b == receiver and field != result and (not source or source == field)
    return False


def _result(
    site: file_subjects.Constructor, tree: ast.Module, param: str
) -> tuple[str, bool] | None:
    fn = site.fn
    args = fn.args
    if (
        not fn.decorator_list
        or len(args.args) != 1
        or args.defaults
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
    ):
        return None
    # If the result is cached, prove both the cache destination and the source
    # checked by the empty-input branch before accepting the returned field.
    source = ""
    match _body(fn):
        case [ast.Assign([ast.Name(receiver)], init), ast.Return(expr)]:
            pass
        case [
            ast.If(
                ast.UnaryOp(
                    ast.Not(),
                    ast.Call(
                        ast.Name("hasattr"), [ast.Name("self"), ast.Constant(str() as cache)], []
                    ),
                ),
                [
                    ast.Assign([ast.Name(data)], ast.Attribute(ast.Name("self"), source)),
                    ast.If(
                        ast.UnaryOp(ast.Not(), ast.Name(test)),
                        [ast.Assign([ast.Attribute(ast.Name("self"), empty)], ast.Constant(""))],
                        [
                            ast.Assign([ast.Name(receiver)], init),
                            ast.Assign([ast.Attribute(ast.Name("self"), dest)], expr),
                        ],
                    ),
                ],
                [],
            ),
            ast.Return(ast.Attribute(ast.Name("self"), result)),
        ] if cache == empty == dest == result and test == data:
            if (
                "hasattr" in site.hidden
                or source == cache
                or cache == param
                or ("self", cache)
                in replacements(
                    ast.Module(body=[n for n in site.cls.body if n is not fn], type_ignores=[])
                )
                or data in ("self", receiver)
                or not _plain_fields(tree, site.cls.name, {cache}, _bindings(tree))
                or (site.cls.name, cache) in replacements(tree)
            ):
                return None
        case _:
            return None
    if receiver == "self" or not _assembled(expr, receiver, source, fn.name):
        return None
    return _encoding(init, site.source.link.target.name, param, site.cls)


def _policy(site: file_subjects.Constructor, tree: ast.Module) -> tuple[str, str, bool] | None:
    members = {n.name: n for _, n in site.members}
    if not {"__init__", "decode", "flush"} <= members.keys() or len(members) != len(site.members):
        return None
    init, decode, flush = (members[key] for key in ("__init__", "decode", "flush"))
    args = _params(init)
    data = _params(decode)
    if len(args) != 2 or args[1] == "codecs" or len(data) != 2 or _params(flush) != ("self",):
        return None
    if (
        "codecs" in site.destination.redirected
        or _bindings(tree)["codecs"] != 1
        or not any(
            isinstance(stmt, ast.Import)
            and any(a.name == "codecs" and not a.asname for a in stmt.names)
            for stmt in tree.body
        )
    ):
        return None
    match _body(init):
        case [
            ast.Assign(
                [ast.Attribute(ast.Name("self"), field)],
                ast.Call(
                    ast.Call(
                        ast.Attribute(ast.Name("codecs"), "getincrementaldecoder"),
                        [ast.Name(param)],
                        [],
                    ),
                    [],
                    [ast.keyword("errors", ast.Constant(str() as errors))],
                ),
            )
        ] if param == args[1] and errors in ("replace", "strict", "ignore"):
            pass
        case _:
            return None
    match _body(decode):
        case [
            ast.Return(
                ast.Call(
                    ast.Attribute(ast.Attribute(ast.Name("self"), a), "decode"),
                    [ast.Name(value)],
                    [],
                )
            )
        ] if a == field and value == data[1]:
            pass
        case _:
            return None
    match _body(flush):
        case [
            ast.Return(
                ast.Call(
                    ast.Attribute(ast.Attribute(ast.Name("self"), b), "decode"),
                    [ast.Constant(b""), ast.Constant(True)],
                    [],
                )
            )
        ] if b == field:
            return param, field, errors == "replace"
        case _:
            return None


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Site, ...]:
    if not sources or not catalog._links:
        return ()
    found = []
    for site in file_subjects.constructors(
        sources, trees, _candidates(catalog), allow_property=True
    ):
        link = site.source.link
        caller, target = trees[link.caller.path], trees[link.target.path]
        if not site.fn.decorator_list or not (policy := _policy(site, target)):
            continue
        param, field, replaces = policy
        cls = site.members[0][0]
        if not _plain_fields(target, cls.name, {field}, _bindings(target)) or not _plain_fields(
            caller, site.cls.name, set(), _bindings(caller)
        ):
            continue
        protected = {
            "__init__",
            "decode",
            "flush",
            "getincrementaldecoder",
            "__getattribute__",
            "__setattr__",
            "__new__",
            "__bases__",
            "__dict__",
            "__str__",
            link.caller.name,
        }
        # A dynamic store on self in an unrelated property owner's method
        # cannot replace a method on the freshly constructed decoder.
        if "*" in _writes(target) or any(
            not protected.isdisjoint(_writes(tree)) or (cls.name, field) in replacements(tree)
            for tree in (caller, target)
        ):
            continue
        if not (encoding := _result(site, caller, param)):
            continue
        codec, supported = encoding
        if (not codec and not supported) or re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", codec):
            found.append(
                Site(
                    _digest(site.cls.name.lower()),
                    _digest(site.fn.name),
                    _codec(codec) if supported else b"",
                    replaces,
                    (link.caller.path, link.target.path),
                )
            )
    return tuple(found)

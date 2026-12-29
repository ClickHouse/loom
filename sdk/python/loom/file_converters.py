"""Locate a guarded converter referenced by a class table in another file."""

from __future__ import annotations

import ast
import re
from functools import cache
from typing import TYPE_CHECKING, NamedTuple

from loom.file_flow_roles import module_import, package_names
from loom.file_links import Link
from loom.file_local_calls import _writes
from loom.file_lookups import _assigned, _body, _params
from loom.file_selection import _EXCLUSION
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _bindings, _digest, _package

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from loom.file_catalog import FileCatalog, _Declaration

    _Terms = Callable[[str], Iterator[bytes]]


_REJECT = re.compile(
    r"\b(?:rejects?|excludes?|disallows?|refuses?|rules? out|guards? against) "
    r"(?:(?:the|a|an) )?(bool(?:ean)?s?|None|nulls?|zeros?)\b",
    re.I,
)
_ASK = re.compile(r"\b(?:which|where|what|why|how|who)\b", re.I)
_TAIL = re.compile(
    r"(?: (?:inputs?|values?|arguments?))?(?: before (rescaling|scaling|conversion|converting)"
    r"(?: (?:the |its )?(?:input|value|argument|it))?(?: (?:to|into) ([a-z]+))?)?",
    re.I,
)
# Every guard `_kind` accepts, in its ASCII spelling, holds one of these.
_GUARD_TEXT = re.compile(r"\bis\b|==|\bisinstance\b")
_BUILTINS = {"bool", "int", "float", "isinstance"}
# A plural stem would collapse a unit ending in s to a different unit.
_UNITS = {
    "millisecond": ("ms", "second", 1000),
    "microsecond": ("us", "second", 1000000),
    "nanosecond": ("ns", "second", 1000000000),
    "kilogram": ("kg", "gram", -1000),
    "kilometer": ("km", "meter", -1000),
}


def _key_words(key: str, terms: _Terms) -> frozenset[bytes]:
    parts = set(key.lower().split("_"))
    units = {_digest("unit:" + abbr) for abbr, _, _ in _UNITS.values() if abbr in parts}
    return frozenset(terms(key)) | units


def _guard(label: str) -> str:
    if label.lower().startswith("bool"):
        return "bool"
    return "zero" if label.lower().startswith("zero") else "none"


class Request(NamedTuple):
    owner: str
    key: bytes | None
    unit: bytes | None
    words: frozenset[bytes]
    guard: str
    scale: int


def request(catalog: FileCatalog, query: str, terms: _Terms) -> Request | None:
    if not _REJECT.search(query):
        return None
    asks = list(_ASK.finditer(query))
    if (
        len(asks) != 1
        or asks[0][0].lower() not in {"where", "which", "what", "how"}
        or not query.isascii()
        or not query.isprintable()
        or len(query) > 256
        or _EXCLUSION.search(query)
        or re.search(r"\b(?:not|never|after|unless|or|and)\b", query, re.I)
    ):
        return None
    action = query[asks[0].end() :].rstrip("?.")
    check = _REJECT.search(action)
    if not check or not (tail := _TAIL.fullmatch(action[check.end() :])):
        return None
    owners = [
        word
        for word in set(re.findall(r"\b[A-Z]\w*\b", query))
        if any(d.kind == "class" for d in catalog._owners.get(word, ()))
    ]
    if len(owners) != 1 or len(catalog._owners[owners[0]]) != 1:
        return None
    owner = owners[0]
    guard = _guard(check[1])
    if any(_guard(m[1]) != guard for m in _REJECT.finditer(query)):
        return None
    text = re.sub(rf"\b{re.escape(owner)}\b", "", query).replace("_", " ")
    keys = set(re.findall(r"\b[a-zA-Z]\w*_\w+\b", query))
    if len(keys) > 1:
        return None
    literal = _digest(keys.pop()) if keys else None
    required = None
    words = set(terms(text))
    scale = int((tail[1] or "").lower().endswith("scaling"))
    target = (tail[2] or "").lower().removesuffix("s")
    for unit, (abbr, base, factor) in _UNITS.items():
        if re.search(rf"\b(?:{unit}s?|{abbr})\b", text, re.I):
            if required:
                return None
            required = _digest("unit:" + abbr)
            words.update(_key_words(abbr, terms))
            if target:
                if target != base or abs(scale) > 1:
                    return None
                scale = factor
    if target and abs(scale) <= 1:
        return None
    return Request(owner, literal, required, frozenset(words), guard, scale)


# "Before converting the cart to an order" changes an object, not the unit of a value.
_SCALED = re.compile(
    r"\b(?:before|after) (?:rescaling|scaling|conversion|converting)"
    r"(?:(?: (?:the |its )?(?:inputs?|values?|arguments?|it))?(?: (?:to|into) [a-z]+)?|"
    r" (?:the |its )?[a-z]+ (?:to|into) (?:kilo|milli|micro|nano|centi)?"
    r"(?:grams?|meters?|seconds?))(?= *(?:[,;?.]|and\b|$))",
    re.I,
)


def requested(query: str) -> bool:
    """A question about a guard around a conversion, in any order or unit.

    A symptom can state both without asking for either.
    """
    return any(_REJECT.search(c) and _SCALED.search(c) for c in _ASK.split(query)[1:])


class Entry(NamedTuple):
    owner: str
    key: bytes
    words: frozenset[bytes]
    path: str
    guard: str
    scale: int


def locate(req: Request, entries: tuple[Entry, ...]) -> tuple[str, ...]:
    paths = [
        e.path
        for e in entries
        if e.owner == req.owner
        and (not req.key or req.key == e.key)
        and (not req.unit or req.unit in e.words)
        and e.words <= req.words
        and e.guard == req.guard
        and (not req.scale or req.scale == e.scale or req.scale == 1 and e.scale)
    ]
    return tuple(paths) if len(paths) == 1 else ()


def _kind(test: ast.expr, arg: str) -> str:
    match test:
        case ast.Compare(ast.Name(a), [ast.Is()], [ast.Constant(None)]) if a == arg:
            return "none"
        case ast.Compare(ast.Name(a), [ast.Eq()], [ast.Constant(value)]) if (
            a == arg and type(value) is int and value == 0
        ):
            return "zero"
        case ast.BoolOp(
            ast.Or(),
            [
                ast.Compare(ast.Name(a), [ast.Is()], [ast.Constant(x)]),
                ast.Compare(ast.Name(b), [ast.Is()], [ast.Constant(y)]),
            ],
        ) if a == b == arg and type(x) is type(y) is bool and x != y:
            return "bool"
        case ast.Call(ast.Name("isinstance"), [ast.Name(a), ast.Name("bool")], []) if a == arg:
            return "bool"
    return ""


def _conversion(fn: ast.FunctionDef) -> tuple[str, int] | None:
    params = _params(fn)
    if len(params) != 1:
        return None
    name = params[0]
    match _body(fn):
        case [ast.If(test, [ast.Raise(exc)], []), *steps, ast.Return(result)] if exc and result:
            kind = _kind(test, name)
        case _:
            return None
    if not kind or len(steps) > 1 or not _BUILTINS.isdisjoint(_bindings(fn)):
        return None
    if steps:
        bound, cast = _assigned(steps[0])
        match cast:
            case ast.Call(ast.Name("int" | "float"), [ast.Name(a)], []) if a == name and bound:
                name = bound
            case _:
                return None
    wrap = (
        isinstance(result, ast.Call)
        and isinstance(result.func, ast.Name)
        and len(result.args) == 1
        and not result.keywords
    )
    if wrap and isinstance(result, ast.Call):
        result = result.args[0]
    match result:
        case ast.BinOp(
            ast.Name(a), (ast.Mult() | ast.Div() | ast.FloorDiv()) as op, ast.Constant(n)
        ) if a == name and type(n) is int and n > 1:
            return kind, -n if isinstance(op, ast.Mult) else n
        case ast.Name(a) if a == name and (steps or wrap):
            return kind, 0
    return None


def _tables(cls: ast.ClassDef) -> Iterator[tuple[str, str, str, str]]:
    names = _bindings(cls, namespace_only=True)
    redirected = _scope(cls).redirected
    for step in cls.body:
        table, values = _assigned(step)
        if (
            not table
            or table in redirected
            or names[table] != 1
            or not isinstance(values, ast.Dict)
        ):
            continue
        keys = [
            k.value for k in values.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
        ]
        if len(set(keys)) != len(values.keys) or "*" in names:
            continue
        for key, ref in zip(keys, values.values, strict=True):
            # Parsed literals may include escaped surrogates even in an ASCII file.
            if not key.isascii() or not key.isidentifier() or len(key) > 128:
                continue
            match ref:
                case ast.Attribute(ast.Name(module), name) if module not in names:
                    yield table, key, module, name
                case ast.Name(name) if name not in names:
                    yield table, key, "", name


def _row(
    catalog: FileCatalog, path: str, node: ast.FunctionDef | ast.ClassDef
) -> _Declaration | None:
    rows = catalog._owners.get(node.name, ())
    if len(rows) == 1:
        row = rows[0]
        kind = "class" if isinstance(node, ast.ClassDef) else "function"
        if (row.path, row.kind, row.start, row.end) == (
            path,
            kind,
            node.lineno,
            node.end_lineno,
        ) and row.qualified == path[:-3].replace("/", ".") + "::" + node.name:
            return row
    return None


def _updates(tree: ast.Module) -> Iterator[str]:
    """Subscript stores and dictionary calls can change a table without rebinding it."""
    for node in ast.walk(tree):
        match node:
            case ast.Subscript(obj, _, ast.Store() | ast.Del()) | ast.Call(
                ast.Attribute(
                    obj,
                    "clear"
                    | "pop"
                    | "popitem"
                    | "setdefault"
                    | "update"
                    | "__setitem__"
                    | "__delitem__"
                    | "__ior__",
                )
            ):
                if (
                    isinstance(obj, ast.Name)
                    and obj.id == "dict"
                    and isinstance(node, ast.Call)
                    and node.args
                ):
                    obj = node.args[0]
                if isinstance(obj, ast.Name):
                    yield obj.id
                elif isinstance(obj, ast.Attribute):
                    yield obj.attr


def _may_match(sources: Mapping[str, str]) -> bool:
    """Whether some file's text can hold a class table and some file's a guarded `raise`:
    without both nothing matches, so nothing is parsed."""
    texts = sources.values()
    return any("class" in t and "{" in t for t in texts) and any(
        "raise" in t and _GUARD_TEXT.search(t) for t in texts
    )


def entries(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module], terms: _Terms
) -> tuple[Entry, ...]:
    if not sources or sum(len(t) for t in sources.values()) > 1024 * 1024:
        return ()
    if not _may_match(sources):
        return ()
    paths = set(sources)
    try:
        for path in paths:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return ()
    helpers = {}
    references = []
    for path in sorted(paths):
        tree = trees[path]
        root = _package(path)
        if root not in paths or path == root or not _module_path(path, paths):
            continue
        names = _bindings(tree, namespace_only=True)
        redirects = _scope(tree).redirected
        if "*" in names:
            continue
        for node in tree.body:
            if (
                not isinstance(node, (ast.ClassDef, ast.FunctionDef))
                or node.decorator_list
                or names[node.name] != 1
                or node.name in redirects
            ):
                continue
            row = _row(catalog, path, node)
            if row and isinstance(node, ast.FunctionDef):
                if (
                    _BUILTINS.isdisjoint(names)
                    and _BUILTINS.isdisjoint(redirects)
                    and (info := _conversion(node))
                ):
                    helpers[node.name] = (row, info)
            elif row and isinstance(node, ast.ClassDef) and not node.keywords:
                for table, key, module, name in _tables(node):
                    if names[module or name] == 1 and (module or name) not in redirects:
                        references.append((row, table, key, module, name))
                        if len(references) > 256:
                            return ()
    if not any(name in helpers for *_, name in references):
        return ()
    writes = {word for path in paths for word in _writes(trees[path])}
    if not writes.isdisjoint(_BUILTINS):
        return ()
    writes.update(word for path in paths for word in _updates(trees[path]))
    exports = cache(package_names)
    out = []
    for owner, table, key, module, name in references:
        if name not in helpers or not writes.isdisjoint(
            {"*", table, owner.name, owner.name + "::*", owner.name + "::" + table, name, module}
        ):
            continue
        fn, (kind, scale) = helpers[name]
        if _package(fn.path) != _package(owner.path) or fn.path == owner.path:
            continue
        link = Link(owner, fn, "references")
        tree = trees[owner.path]
        if module:
            if module_import(tree, link, sources) != module or {
                module,
                "*",
                "__getattr__",
            } & exports(sources[_package(fn.path)]):
                continue
        elif not _direct_import(tree, link, sources):
            continue
        words = _key_words(key, terms)
        if words and words <= _key_words(name, terms):
            out.append(Entry(owner.name, _digest(key), words, fn.path, kind, scale))
    return tuple(out)

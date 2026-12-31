"""Trace a split record through an imported parser to a fallback dictionary key."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import LocationPair, paired_locations, simple_report
from loom.file_lookups import _body
from loom.file_selection import _EXCLUSION, _ordered_anchors
from loom.file_validators import _bindings, _digest, _name

if TYPE_CHECKING:
    from loom.file_links import Link

_SPLIT = re.compile(
    r"[Ww]here are (?:the )?(?:individual )?([a-z]+|[A-Z]{2,})s and ([a-z]+)s split(?: out)?"
)
_KEY = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:choose|select|pick) (?:a|the) (?:lookup )?key "
    r"for (?:an?|the) ([a-z]+) without (?:an?|the) ([a-z]+)"
)


def _initials(text: str) -> frozenset[bytes]:
    return frozenset(map(_digest, re.findall(r"\b[A-Z]{2,}\b", text)))


def _prefixes(word: str) -> frozenset[bytes]:
    # Accept short names exactly. An abbreviation needs at least three letters.
    return frozenset(_digest(word[:n]) for n in range(min(3, len(word)), len(word) + 1))


class Records(NamedTuple):
    owner: bytes
    item: bytes
    source: bytes
    initials: frozenset[bytes]
    field: bytes
    extras: bytes
    preferred: bytes


class Request(NamedTuple):
    query: str
    report: frozenset[bytes]
    owner: str
    item: str
    field: bytes
    extras: frozenset[bytes]
    preferred: frozenset[bytes]

    def candidate(self, link: Link) -> bool:
        return (
            link.kind == "calls"
            and link.target.path.endswith(".py")
            and link.caller.qualified.lower().endswith(f"::{self.owner}::{self.item}s")
            and self.item + "s" in link.target.name.split("_")
        )

    def matches(self, use: Records) -> bool:
        return (
            use.owner == _digest(self.owner)
            and use.item == _digest(self.item)
            and use.source in self.report
            and _initials(self.query) <= use.initials
            and use.field == self.field
            and use.extras in self.extras
            and use.preferred in self.preferred
        )


def request(query: str, pair: LocationPair) -> Request | None:
    if (
        not (left := _SPLIT.fullmatch(pair.first))
        or not (right := _KEY.fullmatch(pair.second))
        or not simple_report(pair.report)
        or _ordered_anchors(pair.report)
        or _EXCLUSION.search(pair.report)
        or re.search(r"\b(?:non|outside|inside|excepting|apart|beyond|unlike)\b", pair.report, re.I)
    ):
        return None
    owner, item, missing = right.groups()
    report = frozenset(re.findall("[a-z]+", pair.report.lower()))
    if item not in report or len({left[1].lower(), left[2], missing}) != 3:
        return None
    # The only exclusion is the missing field checked against the first get.
    return Request(
        query.replace(" without ", " missing ", 1),
        frozenset(map(_digest, report)),
        owner,
        item,
        _digest(left[1].lower()),
        _prefixes(left[2]),
        _prefixes(missing),
    )


def requested(query: str) -> bool:
    """Both questions can fit the form while the report contradicts an operand."""
    pair = paired_locations(query)
    return pair is not None and bool(_SPLIT.fullmatch(pair.first) and _KEY.fullmatch(pair.second))


def _stripped(expr: ast.expr, padding: str) -> str:
    match expr:
        case ast.Call(ast.Attribute(ast.Name(name), "strip"), [] | [ast.Constant(str())], []):
            return name
        case ast.Call(ast.Attribute(ast.Name(name), "strip"), [ast.Name(chars)], []) if (
            chars == padding
        ):
            return name
    return _name(expr)


class _Split(NamedTuple):
    names: tuple[str, str]
    exhausted: tuple[str, ...]


def _parts(
    step: ast.stmt, source: str, *, optional: bool, exhausted: tuple[str, ...]
) -> _Split | None:
    """Check the two outputs and any fallback for a malformed item."""
    failure: ast.stmt | None = None
    match step:
        case ast.Try([split], [ast.ExceptHandler(ast.Name("ValueError"), None, [failure])], [], []):
            step = split
    match step:
        case ast.Assign(
            [ast.Tuple([ast.Name(a), ast.Name(b)])],
            ast.Call(ast.Attribute(ast.Name(base), "split"), [ast.Constant(str(sep)), *limit], []),
        ) if base == source and sep and a != b:
            # A split on every occurrence leaves no copy in any resulting field.
            if any(mark in sep for mark in exhausted):
                return None
            match limit:
                case []:
                    exhausted = (*exhausted, sep)
                case [ast.Constant(int(n))] if type(n) is int and n == 1:
                    pass
                case _:
                    return None
            if failure is None or not optional and isinstance(failure, ast.Break):
                return _Split((a, b), exhausted)
            match failure:
                case ast.Assign([ast.Tuple([x, y])], ast.Tuple([raw, ast.Constant("")])):
                    if optional and (_name(x), _name(y), _name(raw)) == (a, b, source):
                        return _Split((a, b), exhausted)
    return None


def fields(fn: ast.FunctionDef, tree: ast.Module) -> tuple[str, str] | None:
    """Both the fixed field and the dynamic entries must reach the appended dictionary."""
    match _body(fn):
        case [
            ast.Assign([ast.Name(items)], ast.List([])),
            *setup,
            ast.For(ast.Name(part), chunks, [split, build, extras, append], []),
            ast.Return(ast.Name(returned)),
        ] if returned == items:
            pass
        case _:
            return None

    arg = fn.args.args[0].arg
    padding = ""
    for step in setup:
        match step:
            case ast.Assign([ast.Name(pad)], ast.Constant(str())) if pad not in (arg, items):
                padding = pad
            case ast.Assign([ast.Name(output)], value) if (
                output == arg and _stripped(value, padding) == arg
            ):
                continue
            case ast.If(ast.UnaryOp(ast.Not(), check), [ast.Return(empty)], []) if (
                _name(check) == arg and _name(empty) == items
            ):
                continue
            case _:
                return None

    writes = _bindings(fn)
    if writes[items] != 1 or writes["ValueError"] or padding and writes[padding] != 1:
        return None
    exhausted: tuple[str, ...] = ()
    match chunks:
        case ast.Call(
            ast.Attribute(ast.Name("re"), "split"), [ast.Constant(str(pattern)), ast.Name(src)], []
        ):
            if (
                not pattern
                or src != arg
                or writes["re"]
                or not any(
                    isinstance(s, ast.Import)
                    and any(a.name == "re" and not a.asname for a in s.names)
                    for s in tree.body
                )
            ):
                return None
            # Only plain separators are known to disappear. Never run a
            # pattern supplied by the repository.
            if set(r".^$*+?{}[]\|()").isdisjoint(pattern):
                exhausted = (pattern,)
        case ast.Call(ast.Attribute(ast.Name(src), "split"), [ast.Constant(str(sep))], []) if (
            src == arg and sep
        ):
            exhausted = (sep,)
        case _:
            return None
    if not (parts := _parts(split, part, optional=True, exhausted=exhausted)):
        return None
    field, rest = parts.names
    match build, extras, append:
        case (
            ast.Assign([ast.Name(item)], ast.Dict([ast.Constant(str(key))], [head])),
            ast.For(
                ast.Name(entry),
                ast.Call(
                    ast.Attribute(ast.Name(tail), "split"), [ast.Constant(str(delimiter))], []
                ),
                [pair, ast.Assign([ast.Subscript(ast.Name(dest), k)], data)],
                [],
            ),
            ast.Expr(ast.Call(ast.Attribute(ast.Name(out), "append"), [ast.Name(obj)], [])),
        ):
            if (
                _stripped(head, padding) == field
                and delimiter
                and writes[item] == 1
                and tail == rest
                and dest == obj == item
                and out == items
                and (
                    inner := _parts(
                        pair, entry, optional=False, exhausted=(*parts.exhausted, delimiter)
                    )
                )
                and inner.names == (_stripped(k, padding), _stripped(data, padding))
            ):
                return key, rest.removesuffix("s")
    return None


def _get(expr: ast.expr, row: str) -> str:
    match expr:
        case ast.Call(ast.Attribute(ast.Name(obj), "get"), [ast.Constant(str(key))], []) if (
            obj == row and re.fullmatch(r"[a-z]+", key)
        ):
            return key
    return ""


def replacements(tree: ast.Module) -> set[tuple[str, str]]:
    """Direct assignments and calls can replace a class attribute."""
    changed = set()
    for node in ast.walk(tree):
        match node:
            case ast.Attribute(value, name, ast.Store() | ast.Del()):
                changed.add((_name(value), name))
            case ast.Call(
                ast.Name("setattr" | "delattr") | ast.Attribute(_, "setattr" | "delattr"),
                [ast.Name(owner), ast.Constant(str() as field), *_],
            ):
                changed.add((owner, field))
    return changed


def private(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


def private_member(owner: str, name: str) -> bool:
    """Either spelling of a private method can replace the other in a class."""
    return private(name) or name.startswith("_" + owner.lstrip("_") + "__")


def records(
    fn: ast.FunctionDef, cls: ast.ClassDef, name: str, checked: Callable[[], tuple[str, str] | None]
) -> Records | None:
    """Follow the imported call's result to the key and value of the returned mapping."""
    match _body(fn):
        case [
            ast.Assign(
                [ast.Name(raw)],
                ast.Call(
                    ast.Attribute(ast.Attribute(ast.Name(subject), source), "get"),
                    [ast.Constant(str(item))],
                    [],
                ),
            ),
            ast.Assign([ast.Name(index)], ast.Dict([], [])),
            ast.If(ast.Name(test), [call, loop], []),
            ast.Return(ast.Name(result)),
        ]:
            carrier = source.removesuffix("s")
            if (
                subject != fn.args.args[0].arg
                or test != raw
                or result != index
                or fn.name != item + "s"
                or carrier == item
                or not {carrier, fn.name} <= set(name.split("_"))
            ):
                return None
        case _:
            return None
    match call, loop:
        case (
            ast.Assign([ast.Name(rows)], ast.Call(ast.Name(helper), [ast.Name(arg)], [])),
            ast.For(
                ast.Name(row),
                ast.Name(collection),
                [
                    ast.Assign([ast.Name(key)], ast.BoolOp(ast.Or(), [preferred, fallback])),
                    ast.Assign([ast.Subscript(ast.Name(table), ast.Name(slot))], ast.Name(value)),
                ],
                [],
            ),
        ):
            writes = _bindings(fn)
            # A class can mangle distinct spellings into the same local name.
            if any(map(private, (name, *writes))):
                return None
            if (
                writes[name]
                or any(writes[n] != 1 for n in (raw, index, rows, row, key))
                or (helper, arg, collection) != (name, raw, rows)
                or (table, slot, value) != (index, key, row)
            ):
                return None
        case _:
            return None
    first, second = _get(preferred, row), _get(fallback, row)
    if not first or not second or first == second or not (parts := checked()) or second != parts[0]:
        return None
    return Records(
        _digest(cls.name.lower()),
        _digest(item),
        _digest(carrier),
        _initials((ast.get_docstring(cls, clean=False) or "")[:1024]),
        _digest(parts[0]),
        _digest(parts[1]),
        _digest(first),
    )

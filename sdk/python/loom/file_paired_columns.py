"""Locate a method that pads a shorter sequence before pairing two fields."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_keyed_records import private
from loom.file_lookups import _assigned, _body
from loom.file_scoped_pairs import (
    directories_agree,
    indexed_class,
    indexed_method,
    restricted_location,
    supports_class_operands,
)
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_SMALL = "zero one two three four five six seven eight nine ten eleven twelve".split()
_COUNT = r"(?:0|[1-9][0-9]{0,3}|" + "|".join(_SMALL) + ")"
_COLUMNS = rf"({_COUNT}) ([a-z]+) (?:and|but) (?:only |just )?({_COUNT}) ([a-z]+)"
_OBJECT = (
    r"(?:the|my|our|an?) [a-z]+"
    r"(?: (?:for|backed by) (?:the|an?) (?:[a-z]+ )?field)?"
)
_REPORT = re.compile(rf"{_OBJECT} (?:has|contains|receives) {_COLUMNS}")
_GIVEN = re.compile(
    rf"(?:if|when) (?:i|we) (?:give|supply|pass|provide) (?:{_OBJECT} (?:with )?)?{_COLUMNS}"
)
_OWNER = r"([A-Z][A-Za-z0-9_]*)"
_USE = re.compile(rf"(?i:what) does {_OWNER} (?:use|return|provide|supply) as (?:the |a )?([a-z]+)")
_RESULT = re.compile(rf"(?i:what|which) ([a-z]+) does {_OWNER} (?:use|return|provide|supply)")
_ITEM = re.compile(rf"(?:the )?(?:last ([a-z]+)|([a-z]+) (?:number )?({_COUNT}))")


def _count(word: str) -> int:
    return int(word) if word.isdigit() else _SMALL.index(word)


def _key(left: str, right: str) -> bytes:
    return _digest(f"padding:{left}:{right}")


def paths(
    catalog: FileCatalog, query: str, sites: frozenset[tuple[str, bytes]] | None = None
) -> tuple[str, ...] | None:
    if (
        len(query) > 256
        or " for " not in query
        or "does " not in query
        or _OTHER_INTENT.search(query)
    ):
        return None
    parts = sentences(re.sub(" +", " ", query))
    if len(parts) == 2 and not parts[0].asked:
        report, action = parts[0].lower, parts[1].action
        columns = _REPORT.fullmatch(report)
    elif len(parts) == 1:
        report, _, action = parts[0].text.partition(", ")
        columns = _GIVEN.fullmatch(report.lower())
    else:
        return None
    head, _, tail = action.partition(" for ")
    if not columns or restricted_location(report[: columns.start(1)]):
        return None
    if role := _USE.fullmatch(head):
        name, field = role.groups()
    elif result := _RESULT.fullmatch(head):
        field, name = result.groups()
    else:
        return None
    # A name in the report cannot answer a different or extended request.
    if not (item := _ITEM.fullmatch(tail)):
        return ()
    left, primary, right, secondary = columns.groups()
    length, supplied = _count(left), _count(right)
    position = length if item[1] else _count(item[3])
    subject = item[1] or item[2]
    if (
        not supports_class_operands(catalog)
        or not supplied < position <= length
        or primary != subject + ("" if length == 1 else "s")
        or secondary != field + ("" if supplied == 1 else "s")
        or subject == field
        or not (owner := indexed_class(catalog, name))
        or not directories_agree(catalog, query, owner.path)
        or not any(indexed_method(owner, label, rows) for label, rows in catalog._owners.items())
    ):
        return ()
    key = _key(subject + "s", field + "s")
    if sites is not None and (owner.qualified, key) not in sites:
        return ()
    return _locations(query, (owner.path,))


def _field(value: ast.expr | None) -> str:
    match value:
        case ast.Call(ast.Name("tuple"), [ast.Attribute(ast.Name("self"), field)], []):
            return field
    return ""


def _padding(value: ast.expr | None, left: str, right: str) -> bool:
    match value:
        case ast.BinOp(
            ast.Subscript(
                ast.Name(seq),
                ast.Slice(None, ast.Call(ast.Name("len"), [ast.Name(limit)], []), None),
            ),
            ast.Add(),
            ast.BinOp(
                ast.Tuple([ast.Constant()]),
                ast.Mult(),
                ast.Call(
                    ast.Name("max"),
                    [
                        ast.Constant(zero),
                        ast.BinOp(
                            ast.Call(ast.Name("len"), [ast.Name(total)], []),
                            ast.Sub(),
                            ast.Call(ast.Name("len"), [ast.Name(given)], []),
                        ),
                    ],
                    [],
                ),
            ),
        ):
            return (
                type(zero) is int and zero == 0 and limit == total == left and seq == given == right
            )
    return False


def _pairs(step: ast.stmt, left: str, padded: str, formatters: set[str]) -> bool:
    match step:
        case ast.Return(
            ast.GeneratorExp(
                ast.Tuple([first, ast.Name(result)]),
                [
                    ast.comprehension(
                        ast.Tuple([ast.Name(item), ast.Name(label)]),
                        ast.Call(ast.Name("zip"), [ast.Name(a), ast.Name(b)], keywords),
                        [],
                        0,
                    )
                ],
            )
        ):
            if keywords and not (
                len(keywords) == 1
                and keywords[0].arg == "strict"
                and isinstance(keywords[0].value, ast.Constant)
                and type(keywords[0].value.value) is bool
            ):
                return False
            if (
                private(item)
                or private(label)
                or item == label
                or result != label
                or (a, b) != (left, padded)
            ):
                return False
            match first:
                case ast.Name(value):
                    return value == item
                case ast.Call(ast.Name(formatter), [ast.Name(value)], []):
                    return (
                        value == item and formatter in formatters and formatter not in (item, label)
                    )
    return False


BUILTINS = frozenset({"max", "tuple", "zip", "len", "callable", "str"})


def padding(fn: ast.FunctionDef) -> bytes | None:
    steps = _body(fn)
    if len(steps) not in (4, 5):
        return None
    formatters = {arg.arg for arg in (*fn.args.args[1:], *fn.args.kwonlyargs)}
    left, a = _assigned(steps[-4])
    right, b = _assigned(steps[-3])
    padded, value = _assigned(steps[-2])
    if (
        not left
        or not right
        or not padded
        or not (primary := _field(a))
        or not (secondary := _field(b))
        or not _padding(value, left, right)
        or not _pairs(steps[-1], left, padded, formatters | {"str"})
    ):
        return None
    # The optional setup selects a formatter without changing either field.
    if len(steps) == 5:
        target, expr = _assigned(steps[0])
        match expr:
            case ast.IfExp(
                ast.Call(ast.Name("callable"), [ast.Name(test)], []),
                ast.Name(yes),
                ast.Call(ast.Name(factory), [ast.Name(no)], []),
            ) if (
                test == yes == no == target
                and target in formatters
                and factory not in {target, left, right, padded}
            ):
                pass
            case _:
                return None
    writes = _bindings(fn, namespace_only=True)
    if (
        any(private(name) for name in writes)
        or any(writes[name] != 1 for name in (left, right, padded, "self"))
        or BUILTINS.intersection(writes)
    ):
        return None
    return _key(primary, secondary)

"""Bind positional errors and partial results to one sequence operation."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_lookups import _body
from loom.file_selection import _locations, _root
from loom.file_validators import _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_ERROR = r"(?:errors?|failures?|exceptions?)"
_POSITION = r"(?:index|indices|indexes|positions?)"
_PARTIAL = r"partial (?:values?|data|results?|outputs?)"
# Check the complete role, including any qualifier, in snake case or camel case.
_CHILD = re.compile(
    r"_?(?:inner|child|nested|item|element|component|subfield|member|entry)"
    r"(?:_?(?:field|decoder|parser|validator))?",
    re.I | re.ASCII,
)
_PROBLEM = re.compile(
    r"_?(?:(?:error|exception|failure|fault)_?)?"
    r"(?:errors?|exceptions?|problems?|messages?|details?|faults?|reasons?|failures?|issues?|diagnostics?)",
    re.I | re.ASCII,
)
_RESULT = re.compile(
    r"_?(?:partial|recovered|(?:(?:valid|partial|recovered|successful)_?)?"
    r"(?:results?|data|values?|outputs?))",
    re.I | re.ASCII,
)
_FAILURE = (
    r"(?:some|several|multiple|many|two) (?:elements|items|entries|records|inputs) "
    r"(?:fail|raise errors)"
)
_REPORT = re.compile(rf"(?:{_FAILURE} (.+)|(.+), {_FAILURE})", re.I)
_CONTEXT = re.compile(
    r"(?:when|while|on) (loading|reading|decoding|parsing|deserializing|validating) "
    r"(?:(?:an?|the) )?(\w+)",
    re.I,
)
_ASK = re.compile(
    r"(?:(?:explain|describe|show|tell|walk|trace)(?: me)?(?: through)? )?"
    r"(?:where|how) (?:does )?(the loop|its loop|it|\w+) (.+)",
    re.I,
)
_LINK = r"(?:associate|link|map|match|key|record|store|track|group)s?"
_RETAIN = r"(?:(?:keep|retain|collect|append)(?:s|ing)?|(?:preserv|sav)(?:es?|ing))"
_DROP = (
    r"(?:(?:discard|drop|skip|ignore|remove|lose|omit|unlink)s?"
    r"|discarding|dropping|skipping|ignoring|removing|losing|omitting|unlinking)"
)
_ERROR_AT = rf"(?:(?:each|every|the) )?{_ERROR} (?:with|to|by|at|under)"
_VALUES = rf"(?:(?:any|the|their) )?{_PARTIAL}"
_INDEX = re.compile(
    rf"{_LINK} {_ERROR_AT} (?:(?:the|its|their) )?"
    rf"(?:original )?(?:(?:input|element|item) )?{_POSITION}"
)
_KEEP = re.compile(
    rf"{_RETAIN} {_VALUES}"
    r"(?: (?:from|(?:produced|returned) by) (?:the )?(?:inner|child|nested) "
    r"(field|decoder|parser|validator))?"
)
# Veto conflicting claims about the two actions, leaving unrelated prose to ordinary ranking.
_INDEX_CLAIM = re.compile(rf"\b(?:{_LINK}|{_DROP}) {_ERROR_AT} (?:\w+ ){{0,4}}{_POSITION}\b", re.I)
_KEEP_CLAIM = re.compile(rf"\b(?:{_RETAIN}|{_DROP}) {_VALUES}\b", re.I)


def _operation(name: str) -> str:
    stem = _root(name.lstrip("_"))
    return "load" if stem == "deserializ" else stem


def _request(query: str) -> tuple[str, str] | None:
    parts = sentences(query)
    if not 1 <= len(parts) <= 2 or not (ask := _ASK.fullmatch(parts[-1].action)):
        return None
    owner, operation = ask[1], ""
    if len(parts) == 2:
        report = _REPORT.fullmatch(parts[0].text)
        if not report or parts[0].asked or owner.lower() not in ("the loop", "its loop", "it"):
            return None
        if not (context := _CONTEXT.fullmatch(report[1] or report[2])):
            return None
        owner, operation = context[2], _operation(context[1])
    clauses = re.split(r",? (?:while|and) ", ask[2].lower())
    if len(clauses) != 2:
        return None
    if _INDEX.fullmatch(clauses[1]):
        clauses.reverse()
    if not _INDEX.fullmatch(clauses[0]) or not (keep := _KEEP.fullmatch(clauses[1])):
        return None
    if keep[1] and keep[1] != "field":
        verb = keep[1].removesuffix("er").removesuffix("or")
        if operation and operation != verb:
            return None
        operation = verb
    return owner, operation


def sequence_paths(
    catalog: FileCatalog, query: str, sites: Mapping[str, str] | None = None
) -> tuple[str, ...] | None:
    """A passage mentioning both results cannot establish the direction of either claim."""
    if (
        len(query) > 256
        or "partial" not in query.lower()
        or not _INDEX_CLAIM.search(query)
        or not _KEEP_CLAIM.search(query)
        or any(not m.path.endswith(".py") for m in catalog._modules)
    ):
        return None
    if not (request := _request(query)):
        return ()
    owner, operation = request
    if sites is not None and (
        owner not in sites or (operation and operation != _operation(sites[owner]))
    ):
        return ()
    rows = catalog._matches(owner)
    if len(rows) != 1 or rows[0].kind != "class":
        return ()
    return _locations(query, (rows[0].path,))


def _indexed(step: ast.stmt, index: str, error: str, partial: str) -> str:
    match step:
        case ast.Assign([ast.Subscript(ast.Name(table), ast.Name(key))], value):
            pass
        case ast.Expr(
            ast.Call(
                ast.Attribute(ast.Name(table), "update"), [ast.Dict([ast.Name(key)], [value])], []
            )
        ):
            pass
        case _:
            return ""
    if key == index and (
        _name(value) == error
        or isinstance(value, ast.Attribute)
        and _name(value.value) == error
        and value.attr != partial
        and _PROBLEM.fullmatch(value.attr)
    ):
        return table
    return ""


def _recovered(step: ast.stmt, error: str, output: str, partial: str, cast: bool) -> bool:
    match step:
        case ast.If(
            ast.Compare(ast.Attribute(ast.Name(exc), attr), [ast.IsNot()], [ast.Constant(None)]),
            [ast.Expr(ast.Call(ast.Attribute(ast.Name(target), "append"), [value], []))],
            [],
        ) if (exc, attr, target) == (error, partial, output):
            match value:
                case ast.Call(
                    ast.Attribute(ast.Name("typing"), "cast"),
                    [ast.Constant(str()) | ast.Name(), item],
                    [],
                ) if cast:
                    value = item
            return (
                isinstance(value, ast.Attribute)
                and _name(value.value) == error
                and value.attr == partial
            )
    return False


def _loop(
    loop: ast.For, fn: ast.FunctionDef, raised: ast.Call, collections: tuple[str, str], cast: bool
) -> bool:
    match loop:
        case ast.For(
            ast.Tuple([ast.Name(index), ast.Name(item)]),
            ast.Call(ast.Name("enumerate"), [ast.Name(source)], []),
            [
                ast.Try(
                    [ast.Expr(success)],
                    [ast.ExceptHandler(ast.Name(kind), str() as exc, steps)],
                    [],
                    [],
                )
            ],
            [],
        ) if len(fn.args.args) >= 2 and source == fn.args.args[1].arg and len(steps) == 2:
            pass
        case _:
            return False
    match success:
        case ast.Call(
            ast.Attribute(ast.Name(output), "append"),
            [
                ast.Call(
                    ast.Attribute(ast.Attribute(ast.Name("self"), child), action),
                    [ast.Name(arg)],
                    kw,
                )
            ],
            [],
        ) if item == arg and action.lstrip("_") == fn.name.lstrip("_") and _CHILD.fullmatch(child):
            if kw and not (
                fn.args.kwarg
                and len(kw) == 1
                and kw[0].arg is None
                and _name(kw[0].value) == fn.args.kwarg.arg
            ):
                return False
        case _:
            return False
    match raised:
        case ast.Call(
            ast.Name(failure), [ast.Name(table)], [ast.keyword(str() as partial, ast.Name(data))]
        ):
            if isinstance(steps[1], ast.If):
                steps = steps[::-1]
            return (
                failure == kind
                and (table, data) == collections
                and data == output
                and _RESULT.fullmatch(partial) is not None
                and _indexed(steps[1], index, exc, partial) == table
                and _recovered(steps[0], exc, output, partial, cast)
            )
    return False


def _sequence(fn: ast.FunctionDef, cast: bool) -> bool:
    match _body(fn):
        case [
            *prefix,
            first,
            second,
            ast.For() as loop,
            ast.If(ast.Name(errors), [ast.Raise(ast.Call() as raised, None)], []),
            ast.Return(ast.Name(values)),
        ]:
            pass
        case _:
            return False
    if prefix:
        match prefix:
            case [
                ast.If(
                    ast.UnaryOp(ast.Not(), ast.Call(test, [ast.Name(arg)], [])), [ast.Raise()], []
                )
            ] if len(fn.args.args) >= 2 and arg == fn.args.args[1].arg:
                check = test.attr if isinstance(test, ast.Attribute) else _name(test)
                while isinstance(test, ast.Attribute):
                    test = test.value
                if not isinstance(test, ast.Name) or not check.startswith("is_"):
                    return False
            case _:
                return False
    for stmt in (first, second):
        match stmt:
            case ast.Assign([ast.Name(result)], ast.List([])) if result == values:
                continue
            case ast.Assign([ast.Name(table)], ast.Dict([], [])) if table == errors:
                continue
        return False
    local = _bindings(fn)
    return (
        not local["enumerate"]
        and all(n == 1 for n in local.values())
        and _loop(loop, fn, raised, (errors, values), cast and not local["typing"])
    )


def sequence_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[str, str]:
    """Keep only the indexed class and method names after checking both source ranges."""
    sites = {}
    budget = 512 * 1024
    for path, source in sources.items():
        if not all(word in source for word in ("enumerate", "except", "append", "raise")):
            continue
        budget -= len(source)
        if budget < 0:
            return {}
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
        tree = trees[path]
        names = _bindings(tree)
        if names["*"] or names["enumerate"]:
            continue
        cast = (
            names["typing"] == 1
            and not names["cast"]
            and any(
                isinstance(s, ast.Import)
                and any(a.name == "typing" and not a.asname for a in s.names)
                for s in tree.body
            )
        )
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or names[cls.name] != 1:
                continue
            rows = catalog._matches(cls.name)
            if len(rows) != 1 or rows[0].kind != "class" or rows[0].path != path:
                continue
            if rows[0].qualified != path[:-3].replace("/", ".") + "::" + cls.name:
                continue
            methods = [
                fn for fn in cls.body if isinstance(fn, ast.FunctionDef) and _sequence(fn, cast)
            ]
            if len(methods) != 1:
                continue
            fn = methods[0]
            found = catalog._matches(cls.name + "." + fn.name)
            if (
                not names[fn.name]
                and len(found) == 1
                and found[0].kind in ("function", "method")
                and found[0].path == path
                and found[0].qualified == rows[0].qualified + "::" + fn.name
                and _member(tree, rows[0], found[0])
            ):
                sites[rows[0].name] = found[0].name
    return sites

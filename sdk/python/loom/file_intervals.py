"""Match a named version restriction to both excluded ends for one variant."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_lookups import _body, _params
from loom.file_validators import _bindings

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_NUMBER = r"(?:0|[1-9][0-9]{0,3})"
_VERSION = rf"({_NUMBER})\.({_NUMBER})"
_REQUEST = re.compile(
    rf"(?:Which|What|which|what) (?:check|branch|condition|guard) (?:in|inside) (\w+) "
    rf"(?:restricts|limits|bounds) (?:support for )?(?:({_NUMBER})[- ]bit )?"
    r"([A-Za-z][A-Za-z0-9_]*) "
    rf"to (?:([A-Za-z]+) )?{_VERSION} (and|through|to) {_VERSION}[?.]?"
)
_TUPLE = re.compile(r"[<>]\s*\(\s*\d+\s*,\s*\d+\s*\)")


def _key(name: str, variant: str, low: tuple[int, int], high: tuple[int, int]) -> bytes:
    return sha256(f"{name}\0{variant}\0{low}\0{high}".encode()).digest()


def interval_request(catalog: FileCatalog, query: str) -> bytes | None:
    if len(query) > 256 or not (m := _REQUEST.fullmatch(query)):
        return None
    name, width, variant, scope, a, b, join, c, d = m.groups()
    matches = catalog._matches(name)
    if (
        len(matches) != 1
        or matches[0].kind != "function"
        or not matches[0].path.endswith(".py")
        or matches[0].qualified.count("::") != 1
    ):
        return None
    if scope and scope not in ("version", "versions", "release", "releases"):
        platform = scope.removesuffix("OS").lower()
        if not platform or platform not in name.lower().split("_"):
            return None
    low, high = (int(a), int(b)), (int(c), int(d))
    if low >= high or (join == "and" and high != (low[0], low[1] + 1)):
        return None
    if width:
        initials = "".join(x for x in variant if x.isupper())
        variant = (initials if variant.isalpha() and len(initials) > 1 else variant) + width
    return _key(name, variant.lower(), low, high)


def _limit(expr: ast.expr, param: str) -> tuple[str, tuple[int, int]] | None:
    match expr:
        case ast.Compare(
            ast.Name(subject),
            [ast.Lt() | ast.Gt() as op],
            [ast.Tuple([ast.Constant(major), ast.Constant(minor)])],
        ) if (
            subject == param
            and type(major) is int
            and type(minor) is int
            and 0 <= major <= 9999
            and 0 <= minor <= 9999
        ):
            return ("low" if isinstance(op, ast.Lt) else "high"), (major, minor)
    return None


def _range(fn: ast.FunctionDef, version: str, branch: ast.If) -> bytes | None:
    match branch:
        case ast.If(
            test=ast.Compare(ast.Name(), [ast.Eq()], [ast.Constant(str() as variant)]),
            body=[
                ast.If(
                    test=ast.BoolOp(ast.Or(), [first, second]),
                    body=[ast.Return(ast.List([]) | ast.Constant(False) | ast.Constant(None))],
                    orelse=[],
                ),
                *_,
            ],
        ) if variant.isascii() and variant.isidentifier():
            left = _limit(first, version)
            right = _limit(second, version)
            if left and right and left[0] != right[0]:
                bounds = dict((left, right))
                return _key(fn.name, variant.lower(), bounds["low"], bounds["high"])
    return None


def _checks(fn: ast.FunctionDef) -> set[bytes]:
    params = _params(fn)
    if len(params) != 2 or any(x != 1 for k, x in _bindings(fn).items() if k in params):
        return set()
    for step in _body(fn):
        if isinstance(step, (ast.Assign, ast.AnnAssign)):
            continue
        break
    else:
        return set()
    # A repeated discriminator in an earlier branch makes a later condition unreachable.
    keys = set()
    seen: set[str] = set()
    selector = ""
    while isinstance(step, ast.If):
        match step.test:
            case ast.Compare(ast.Name(name), [ast.Eq()], [ast.Constant(str() as code)]) if (
                name in params
            ):
                if (selector and name != selector) or code.lower() in seen:
                    return set()
                selector = name
                seen.add(code.lower())
                version = params[1] if params[0] == name else params[0]
                if key := _range(fn, version, step):
                    keys.add(key)
            case _:
                return set()
        if len(step.orelse) != 1:
            break
        step = step.orelse[0]
    return keys


def interval_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[bytes, str]:
    result = {}
    budget = 512 * 1024
    for path, source in sources.items():
        if not _TUPLE.search(source) or " or " not in source:
            continue
        budget -= len(source)
        if budget < 0:
            return {}
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            continue
        module = trees[path]
        assigned = _bindings(module)
        for fn in module.body:
            if not isinstance(fn, ast.FunctionDef) or assigned[fn.name] != 1 or assigned["*"]:
                continue
            rows = catalog._owners.get(fn.name, ())
            if len(rows) != 1 or (rows[0].path, rows[0].start, rows[0].end) != (
                path,
                fn.lineno,
                fn.end_lineno,
            ):
                continue
            for key in _checks(fn):
                result[key] = path
    return result

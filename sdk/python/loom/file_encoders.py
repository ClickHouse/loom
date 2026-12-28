"""Match a reported output to the order of optional inputs in a Python encoder."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_lookups import _body, _function, _params
from loom.file_selection import _OTHER_INTENT, _locations
from loom.file_subjects import _scope
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_SUBJECT = r"(?:a|an|the|my|our) (?:mock |sample )?(?P<subject>[a-z]+)"
_FORMAT = r"(?:plain text|[a-z]+)"
_OPTIONS = (
    r"(?:i|we) (?:supplied|provided|passed|set) (?:both )?"
    rf"(?P<a>{_FORMAT}) and (?P<b>{_FORMAT})"
)
_SELECTED = rf"(?P<chosen>{_FORMAT})"
_OUTCOME = re.compile(
    rf"{_SUBJECT} (?:came back|arrived|was encoded|was returned) as {_SELECTED} "
    rf"(?:although|even though) {_OPTIONS}"
)
_INPUTS = re.compile(
    rf"{_OPTIONS} for {_SUBJECT} (?:and|but) (?:only )?"
    rf"(?:got|received) (?:the )?{_SELECTED}(?: back)?"
)
_CHOICE = re.compile(
    r"(?:which|what) (?:branch|function|condition) (?:selects|chooses|decides|determines) "
    r"(?:the|which) (?:body|format|input|value) (?:to encode|that (?:gets|is) encoded)"
)


class Site(NamedTuple):
    path: str
    encoder: str
    order: tuple[bytes, ...]


def _format(value: str) -> str:
    return "text" if value == "plain text" else value


def _owner(catalog: FileCatalog, name: str) -> str:
    rows = catalog._owners.get(name, ())
    if len(rows) != 1:
        return ""
    row = rows[0]
    if (
        row.kind != "function"
        or not row.path.endswith(".py")
        or row.qualified != row.path[:-3].replace("/", ".") + "::" + name
    ):
        return ""
    return row.path


def _groups(catalog: FileCatalog) -> dict[str, list[str]]:
    by_path: dict[str, list[str]] = {}
    for name in catalog._owners:
        if name.startswith("encode_") and (path := _owner(catalog, name)):
            by_path.setdefault(path, []).append(name)
    return {path: names for path, names in by_path.items() if 3 <= len(names) <= 64}


def paths(
    catalog: FileCatalog, query: str, sites: tuple[Site, ...] | None = None
) -> tuple[str, ...] | None:
    if len(query) > 256 or "encod" not in query.lower() or _OTHER_INTENT.search(query):
        return None
    parts = sentences(re.sub(" +", " ", query))
    if len(parts) != 2 or parts[0].asked or not _CHOICE.fullmatch(parts[1].action.lower()):
        return None
    report = _OUTCOME.fullmatch(parts[0].lower) or _INPUTS.fullmatch(parts[0].lower)
    if not report or not all(m.path.endswith(".py") for m in catalog._modules):
        return None
    a, b, chosen = map(_format, report.group("a", "b", "chosen"))
    if a == b or chosen not in (a, b):
        return ()
    encoder = "encode_" + report["subject"]
    path = _owner(catalog, encoder)
    if not path or any(
        arg == report["subject"] or _owner(catalog, "encode_" + arg) != path for arg in (a, b)
    ):
        return ()
    if sites is None:
        if path not in _groups(catalog):
            return ()
    else:
        left, right = _digest(chosen), _digest(b if chosen == a else a)
        if not any(
            site.path == path
            and site.encoder == encoder
            and left in site.order
            and right in site.order
            and site.order.index(left) < site.order.index(right)
            for site in sites
        ):
            return ()
    return _locations(query, (path,))


def _order(fn: ast.FunctionDef) -> tuple[str, ...]:
    """Every guarded return must pass the tested parameter to its own encoder."""
    params = _params(fn)
    if (
        getattr(fn, "type_params", ())
        or not 2 <= len(params) <= 16
        or len(fn.args.defaults) != len(params)
        or not all(isinstance(d, ast.Constant) and d.value is None for d in fn.args.defaults)
    ):
        return ()
    body = _body(fn)
    if not body:
        return ()
    branches: list[ast.stmt] = body[:1]
    order: list[str] = []
    while len(branches) == 1 and isinstance(step := branches[0], ast.If):
        match step:
            case ast.If(
                test=ast.Compare(ast.Name(arg), [ast.IsNot()], [ast.Constant(None)]),
                body=[ast.Return(ast.Call(ast.Name(helper), [ast.Name(value)], []))],
            ) if arg in params and arg == value and helper == "encode_" + arg:
                if arg in order:
                    return ()
                order.append(arg)
                branches = step.orelse
            case _:
                return ()
    if len(order) != len(params):
        return ()
    # Even a late annotation can make an encoder local to this function.
    # Only an optional fallback return may follow the dispatch chain.
    tail = branches + body[1:]
    if tail and (len(tail) != 1 or not isinstance(tail[0], ast.Return)):
        return ()
    if any(isinstance(node, (ast.Yield, ast.YieldFrom, ast.NamedExpr)) for node in ast.walk(fn)):
        return ()
    if any("encode_" + arg in params for arg in order):
        return ()
    return tuple(order)


def _accepts_value(fn: ast.FunctionDef) -> bool:
    """The guarded call supplies one positional argument and no keywords."""
    args = fn.args
    total = len(args.posonlyargs) + len(args.args)
    return (
        (total > 0 or args.vararg is not None)
        and total - len(args.defaults) <= 1
        and all(value is not None for value in args.kw_defaults)
    )


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Site, ...]:
    if not sources:
        return ()
    found = []
    for path, names in _groups(catalog).items():
        if path not in sources or "None" not in sources[path]:
            continue
        try:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            continue
        tree = trees[path]
        counts = _bindings(tree, namespace_only=True)
        redirected = _scope(tree).redirected
        if counts["*"]:
            continue
        helpers = {
            name: fn
            for name in names
            if name not in redirected
            and counts[name] == 1
            and (fn := _function(catalog, tree, path, name))
            and not fn.decorator_list
        }
        for name, fn in helpers.items():
            if (order := _order(fn)) and all(
                "encode_" + arg in helpers
                and "encode_" + arg != name
                and _accepts_value(helpers["encode_" + arg])
                for arg in order
            ):
                found.append(Site(path, name, tuple(_digest(arg) for arg in order)))
    return tuple(found)

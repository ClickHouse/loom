"""Attribute an item lookup and its fallback to the function making the choice."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from loom.file_intent import location_request
from loom.file_links import Link
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _ordered_anchors
from loom.file_validators import _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_UNSUPPORTED = re.compile(
    r"\b(?:never|not|no|only|before|after|always|rather|except|elsewhere|another|"
    r"unless|override|definition|defines?|also|then|instead|implementation|caller|callee)\b",
    re.I,
)
_KEY = (
    r"(?:an? |the )?(?:mapping|dictionary|dict|item|subscription)(?: key| entry| access| lookup)?"
)
_ATTR = r"(?:an? |the )?(?:property|attribute)(?: access| lookup)?"
_OPTIONS = rf"(?:{_ATTR} (?:or|and) {_KEY}|{_KEY} (?:or|and) {_ATTR})"
_CHOICE = re.compile(
    rf"(?:choose|decide|pick) between {_OPTIONS}|"
    rf"(?:choose|decide|determine|check) (?:whether to (?:try|read|use) {_OPTIONS} first|"
    r"(?:one|what) to (?:try|read|use) first|(?:the )?(?:order|precedence|priority)(?: of "
    rf"{_OPTIONS})?|when to fall back)"
)
_FALLBACK = re.compile(rf"fall back to {_ATTR} (?:when|if) {_KEY} (?:fails|is missing|is absent)")
_BUILTINS = {
    "getattr",
    "hasattr",
    "KeyError",
    "IndexError",
    "AttributeError",
    "LookupError",
    "TypeError",
}


def _precedence(action: str, name: str) -> bool:
    # A reported failure or the word "first" alone does not identify a lookup.
    match = re.fullmatch(r"where does (?:it|#) (.+)", action.replace(name, "#").lower())
    if not match:
        return False
    if _FALLBACK.fullmatch(match[1]):
        return True
    choice, _, other = match[1].partition(" and when to ")
    return bool(_CHOICE.fullmatch(choice)) and other in ("", "fall back")


def lookup_request(catalog: FileCatalog, query: str) -> tuple[Link, bool] | None:
    if not catalog._links or not (1 <= len(query) <= 256):
        return None
    # An indirect question about precedence still requests just one location.
    loc = location_request(re.sub(r"\bwhich to\b", "one to", query, flags=re.I))
    if (
        not loc
        or _EXCLUSION.search(query)
        or _UNSUPPORTED.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or not re.fullmatch(r"[a-zA-Z_. ,?'-]+", query)
    ):
        return None
    names = _ordered_anchors(query)
    if len(names) != 1 or names[0].count(".") != 1 or not _precedence(loc.action, names[0]):
        return None
    words = set(re.findall(r"[a-z]+", query.replace(names[0], "").lower()))
    if not (
        words & {"attribute", "property"}
        and words & {"mapping", "dictionary", "dict", "item", "subscription"}
    ):
        return None
    rows = catalog._matches(names[0])
    if len(rows) != 1 or not rows[0].path.endswith(".py"):
        return None
    links = [e for e in catalog._links if e.kind == "calls" and e.caller is rows[0]]
    if len(links) == 1 and links[0].target.path.endswith(".py"):
        return links[0], bool(words & {"dotted", "nested", "dot"})
    return None


def _body(fn: ast.FunctionDef) -> list[ast.stmt]:
    return fn.body[1:] if ast.get_docstring(fn, clean=False) is not None else fn.body


def _params(fn: ast.FunctionDef) -> tuple[str, ...]:
    a = fn.args
    names = tuple(arg.arg for arg in a.args)
    if (
        fn.decorator_list
        or a.vararg
        or a.kwarg
        or a.kwonlyargs
        or a.posonlyargs
        or len(set(names)) != len(names)
        or _BUILTINS.intersection(names)
    ):
        return ()
    return names


def _forward(expr: ast.expr | None, args: tuple[str, ...]) -> str:
    if isinstance(expr, ast.Call) and not expr.keywords and tuple(map(_name, expr.args)) == args:
        return _name(expr.func)
    return ""


def _wrapper(catalog: FileCatalog, link: Link, tree: ast.Module) -> int:
    caller, target = link.caller, link.target
    top, sep, method = caller.qualified.rpartition("::")
    cls = [
        d
        for d in catalog._owners.get(top.split("::")[-1], ())
        if d.qualified == top and d.path == caller.path and d.kind == "class"
    ]
    if (
        not sep
        or method != caller.name
        or len(cls) != 1
        or not (pair := _member(tree, cls[0], caller))
    ):
        return 0
    owner, fn = pair
    names = _bindings(tree)
    params = _params(fn)[1:]
    body = _body(fn)
    if (
        len(params) not in (2, 3)
        or len(body) != 1
        or not isinstance(body[0], ast.Return)
        or _forward(body[0].value, params) != target.name
        or _bindings(fn)[target.name]
        or names["*"]
        or names[target.name] != 1
        or names[owner.name] != 1
    ):
        return 0
    path = target.path[:-3].replace("/", ".")
    for n in tree.body:
        if not isinstance(n, ast.ImportFrom) or not n.module:
            continue
        if not any(a.name == target.name and not a.asname for a in n.names):
            continue
        if (n.level == 1 and n.module == path.rsplit(".", 1)[-1]) or (
            not n.level and "." in n.module and ("." + path).endswith("." + n.module)
        ):
            return len(params)
    return 0


def _choice(fn: ast.FunctionDef, arity: int) -> bool:
    params = _params(fn)
    if len(params) != arity:
        return False
    obj, key, *_ = params
    steps = _body(fn)
    if len(steps) == 2:
        match steps[0]:
            case ast.If(
                test=ast.UnaryOp(
                    ast.Not(),
                    ast.Call(
                        ast.Name("hasattr"), [ast.Name(subject), ast.Constant("__getitem__")], []
                    ),
                ),
                body=[ast.Return(value)],
                orelse=[],
            ) if subject == obj and _forward(value, params) == "getattr":
                steps = steps[1:]
    match steps:
        case [
            ast.Try(
                body=[ast.Return(ast.Subscript(ast.Name(subject), ast.Name(index)))],
                handlers=[ast.ExceptHandler(exc, None, [ast.Return(fallback)])],
                orelse=[],
                finalbody=[],
            )
        ] if (subject, index) == (obj, key) and _forward(fallback, params) == "getattr":
            kinds = {_name(t) for t in exc.elts} if isinstance(exc, ast.Tuple) else {_name(exc)}
            return kinds <= _BUILTINS - {"getattr", "hasattr"} and bool(
                kinds & {"KeyError", "LookupError"}
            )
    return False


def _walk(fn: ast.FunctionDef) -> str:
    """A dotted lookup must use the same operation for every hop and for a bare key."""
    params = _params(fn)
    if len(params) not in (2, 3):
        return ""
    obj, key, *rest = params
    match _body(fn):
        case [
            ast.If(
                test=ast.Compare(ast.Constant("."), [ast.In()], [ast.Name(test)]),
                body=[
                    ast.For(
                        target=ast.Name(piece),
                        iter=ast.Call(
                            ast.Attribute(ast.Name(split), "split"), [ast.Constant(".")], []
                        ),
                        body=[ast.Assign([ast.Name(left)], step)],
                        orelse=[],
                    )
                ],
                orelse=[ast.Assign([ast.Name(right)], single)],
            ),
            ast.Return(ast.Name(result)),
        ] if test == split == key and left == right == result == obj and piece not in params:
            name = _forward(single, params)
            if name and name == _forward(step, (obj, piece, *rest)) and not _bindings(fn)[name]:
                return name
    return ""


def _function(
    catalog: FileCatalog, tree: ast.Module, path: str, name: str
) -> ast.FunctionDef | None:
    qualified = path[:-3].replace("/", ".") + "::" + name
    decls = [
        d
        for d in catalog._owners.get(name, ())
        if d.path == path and d.qualified == qualified and d.kind == "function"
    ]
    if len(decls) != 1:
        return None
    for fn in tree.body:
        if (
            isinstance(fn, ast.FunctionDef)
            and fn.name == name
            and (fn.lineno, fn.end_lineno) == (decls[0].start, decls[0].end)
        ):
            return fn
    return None


def lookup_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[Link, bool]:
    """Save the verified edge and whether its helper can walk a path."""
    if not sources:
        return {}
    candidates = [
        e
        for e in catalog._links
        if e.kind == "calls"
        and e.caller.qualified.count("::") == 2
        and e.target.qualified.count("::") == 1
        and e.caller.path.rpartition("/")[0] == e.target.path.rpartition("/")[0]
        and e.caller.end - e.caller.start <= 24
        and e.target.path in sources
        and "getattr" in sources[e.target.path]
        and "except" in sources[e.target.path]
    ]
    paths = {d.path for link in candidates for d in (link.caller, link.target)}
    if (
        not 0 < len(candidates) <= 24
        or not paths <= sources.keys()
        or sum(len(sources[p]) for p in paths) > 512 * 1024
    ):
        return {}
    try:
        for p in paths:
            if p not in trees:
                trees[p] = ast.parse(sources[p])
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}
    result = {}
    for link in candidates:
        target = link.target
        module = trees[target.path]
        if not (arity := _wrapper(catalog, link, trees[link.caller.path])):
            continue
        bindings = _bindings(module)
        if bindings[target.name] != 1 or any(bindings[n] for n in _BUILTINS | {"*"}):
            continue
        fn = _function(catalog, module, target.path, target.name)
        if (
            not fn
            or (fn.lineno, fn.end_lineno) != (target.start, target.end)
            or len(_params(fn)) != arity
        ):
            continue
        if _choice(fn, arity):
            result[link] = False
        elif (
            (helper := _walk(fn))
            and bindings[helper] == 1
            and (sub := _function(catalog, module, target.path, helper))
            and _choice(sub, arity)
        ):
            result[link] = True
    return result

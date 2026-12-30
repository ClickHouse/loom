"""Attribute an item lookup and its fallback to the function making the choice."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import _LOCATION, location_request
from loom.file_links import Link
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _OTHER_OWNER, _ordered_anchors
from loom.file_validators import _attr, _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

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
_SETTING = re.compile(r"""(?<![\w.])([A-Za-z_]\w*)\s*=\s*(['"])([A-Za-z_]\w*)\.([A-Za-z_]\w*)\2""")
_COMPONENT = re.compile(
    r"(?:(?:decide|determine|choose)s? to )?(?:looks? up|resolves?|reads?|access(?:es)?) "
    r"(?:each|every) (?:part|component|segment|step)"
    r"(?: of (?:(?:an?|the|this|that) )?(?:dotted|nested) (?:key|path))?"
)
_BUILTINS = {
    "getattr",
    "hasattr",
    "KeyError",
    "IndexError",
    "AttributeError",
    "LookupError",
    "TypeError",
}


def _precedence(action: str, name: str = "") -> bool:
    # A reported failure or the word "first" alone does not identify a lookup.
    action = action.replace(name, "#") if name else action
    match = re.fullmatch(r"where does (?:it|#) (.+)", action.lower())
    if not match:
        return False
    if _FALLBACK.fullmatch(match[1]):
        return True
    choice, _, other = match[1].partition(" and when to ")
    return bool(_CHOICE.fullmatch(choice)) and other in ("", "fall back")


class Lookup(NamedTuple):
    link: Link
    dotted: bool = False
    operation: str = ""


def _example(catalog: FileCatalog, query: str) -> tuple[str, bool, str] | None:
    """Bind the keyword to an accessor on the class that owns the reported operation."""
    # The indirect question describes the lookup, not another requested location.
    loc = location_request(re.sub(r"\bhow to\b", "to", query, flags=re.I))
    if not loc or not (setting := _SETTING.search(loc.report)):
        return None
    action = _LOCATION.sub("", loc.action, count=1).lower().removeprefix("does it ")
    if not _COMPONENT.fullmatch(action) and not _precedence(loc.action):
        return None
    keyword, _, obj, key = setting.groups()
    examples = loc.report[setting.end() :].lstrip(" ,.")
    item = rf"""{obj}\[\s*(?:"{key}"|'{key}')\s*\]"""
    attr = rf"{obj}\.{key}"
    if not re.fullmatch(
        rf"(?:[Bb]oth )?(?:{item} and {attr}|{attr} and {item})(?: work| succeed)?",
        examples,
    ):
        return None
    context = loc.report[: setting.start()].strip()
    operation = re.fullmatch(
        r"(?i:(?:(?:when|while|if) )?(?:i|we) )(\w+)(?: (?:an? |the )?[a-z]+)? (?:with|using)",
        context,
    )
    if not operation or len(operations := catalog._matches(operation[1])) != 1:
        return None
    if operations[0].kind != "function" or operations[0].qualified.count("::") != 2:
        return None
    owner = operations[0].qualified.rpartition("::")[0]
    callers = {
        edge.caller.name
        for edge in catalog._links
        if edge.kind == "calls"
        and edge.caller.qualified.rpartition("::")[0] == owner
        and edge.caller.name.partition("_")[2] == keyword
    }
    if len(callers) != 1:
        return None
    return owner.split("::")[-1] + "." + callers.pop(), True, operations[0].name


def _named(query: str) -> tuple[str, bool, str] | None:
    if not re.fullmatch(r"[a-zA-Z_. ,?'-]+", query):
        return None
    # An indirect question about precedence still requests just one location.
    loc = location_request(re.sub(r"\bwhich to\b", "one to", query, flags=re.I))
    names = _ordered_anchors(query)
    if not loc or len(names) != 1 or names[0].count(".") != 1:
        return None
    if not _precedence(loc.action, names[0]):
        return None
    words = set(re.findall(r"[a-z]+", query.replace(names[0], "").lower()))
    if not (
        words & {"attribute", "property"}
        and words & {"mapping", "dictionary", "dict", "item", "subscription"}
    ):
        return None
    return names[0], bool(words & {"dotted", "nested", "dot"}), ""


def lookup_request(catalog: FileCatalog, query: str) -> Lookup | None:
    if (
        not catalog._links
        or not 1 <= len(query) <= 256
        or _EXCLUSION.search(query)
        or _UNSUPPORTED.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
    ):
        return None
    request = _example(catalog, query) if "=" in query else _named(query)
    if not request:
        return None
    name, dotted, operation = request
    rows = catalog._matches(name)
    if len(rows) != 1 or not rows[0].path.endswith(".py"):
        return None
    links = [e for e in catalog._links if e.kind == "calls" and e.caller is rows[0]]
    if len(links) == 1 and links[0].target.path.endswith(".py"):
        return Lookup(links[0], dotted, operation)
    return None


def _assigned(node: ast.stmt) -> tuple[str, ast.expr | None]:
    match node:
        case ast.AnnAssign(ast.Name(key), _, expr) | ast.Assign([ast.Name(key)], expr):
            return key, expr
    return "", None


def _body(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.stmt]:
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


def _wrapper(
    catalog: FileCatalog, link: Link, tree: ast.Module
) -> tuple[int, _Declaration, ast.ClassDef] | None:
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
        return None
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
        return None
    path = target.path[:-3].replace("/", ".")
    for n in tree.body:
        if not isinstance(n, ast.ImportFrom) or not n.module:
            continue
        if not any(a.name == target.name and not a.asname for a in n.names):
            continue
        if (n.level == 1 and n.module == path.rsplit(".", 1)[-1]) or (
            not n.level and "." in n.module and ("." + path).endswith("." + n.module)
        ):
            return len(params), cls[0], owner
    return None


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


def _callback(loop: ast.For, result: str, accessor: str, record: str) -> bool:
    """A method on the current item receives the accessor and supplies the returned value."""
    collection = loop.iter
    match collection:
        case ast.Call(ast.Attribute(source, "items" | "values"), [], []):
            collection = source
    if not _attr(collection) or loop.orelse:
        return False
    item = (
        loop.target.elts[-1]
        if isinstance(loop.target, ast.Tuple) and loop.target.elts
        else loop.target
    )
    match loop.body:
        case [
            ast.Assign(
                [ast.Name(value)],
                ast.Call(ast.Attribute(ast.Name(receiver)), args, [ast.keyword(str(), argument)]),
            ),
            *middle,
            ast.Assign([ast.Subscript(ast.Name(output))], ast.Name(saved)),
        ]:
            for step in middle:
                match step:
                    case ast.Assign([ast.Name(name)]) if name not in {output, receiver, value}:
                        continue
                    case ast.If(ast.Compare(ast.Name(test)), [ast.Continue()], []) if test == value:
                        continue
                return False
            return (
                _name(item) == receiver
                and record in map(_name, args)
                and _attr(argument) == accessor
                and result == output
                and value == saved
            )
    return False


def _transform(step: ast.stmt, source: str, result: str) -> bool:
    """A guarded transform must consume the value it replaces and preserve it on bypass."""
    match step:
        case ast.If(
            ast.Subscript(table, ast.Name(tag)),
            [ast.Assign([ast.Name(out)], ast.Call(func, [ast.Name(key), ast.Name(arg)]))],
            other,
        ) if _attr(table) and _attr(func) and tag == key and arg == source and out == result:
            if source == result:
                return not other
            match other:
                case [ast.Assign([ast.Name(left)], ast.Name(right))]:
                    return left == result and right == source
    return False


def _per_item(step: ast.stmt, fn: ast.FunctionDef, record: str) -> bool:
    """A collection branch may reenter the same method in single-item mode."""
    match step:
        case ast.If(
            ast.BoolOp(
                ast.And(),
                [
                    ast.Name(mode),
                    ast.Compare(ast.Name(test), [ast.IsNot()], [ast.Constant(None)]),
                ],
            ),
            [
                ast.Return(
                    ast.ListComp(
                        ast.Call(
                            method, [ast.Name(item)], [ast.keyword(flag, ast.Constant(False))]
                        ),
                        [ast.comprehension(ast.Name(target), ast.Name(source), [], 0)],
                    )
                )
            ],
            [],
        ):
            return (
                _attr(method) == fn.name
                and item == target
                and source == test == record
                and mode == flag
                and any(p.arg == mode for p in fn.args.kwonlyargs)
            )
    return False


def _returned_member(fn: ast.FunctionDef, accessor: str, arity: int) -> str:
    """Follow only the statement that supplies the return value."""
    if not isinstance(fn.body[-1], ast.Return) or len(fn.args.args) < 2:
        return ""
    record = fn.args.args[1].arg
    returned = fn.body[-1].value
    steps = fn.body[:-1]
    if result := _name(returned):
        if steps and _transform(steps[-1], result, result):
            steps = steps[:-1]
        if not steps:
            return ""
        last = steps.pop()
        if isinstance(last, ast.For) and _callback(last, result, accessor, record):
            return accessor
        if not isinstance(last, ast.Assign) or list(map(_name, last.targets)) != [result]:
            return ""
        returned = last.value
    if not isinstance(returned, ast.Call) or not returned.args:
        return ""
    name = _attr(returned.func)
    source = _name(returned.args[0])
    if name == accessor:
        if source != record or len(returned.args) != arity or returned.keywords:
            return ""
        key = returned.args[1]
        if not isinstance(key, ast.Attribute) or _name(key.value) != record:
            return ""
        if key.attr != accessor.partition("_")[2]:
            return ""
    elif source != record and not (steps and _transform(steps[-1], record, source)):
        return ""
    return name


def _operations(
    catalog: FileCatalog,
    tree: ast.Module,
    cls: _Declaration,
    owner: ast.ClassDef,
    accessor: str,
    arity: int,
) -> set[str]:
    """The operation may reach the accessor through one sibling on the same receiver."""
    if len(owner.body) > 64:
        return set()
    calls = {}
    for fn in owner.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name == accessor:
            continue
        target = _returned_member(fn, accessor, arity)
        if not target or target == fn.name:
            continue
        rows = [
            d
            for d in catalog._owners.get(fn.name, ())
            if d.qualified == cls.qualified + "::" + fn.name and d.path == cls.path
        ]
        if len(rows) != 1 or not _member(tree, cls, rows[0]):
            continue
        record = fn.args.args[1].arg
        if any(
            any(isinstance(n, (ast.Return, ast.Raise)) for n in ast.walk(step))
            and not _per_item(step, fn, record)
            for step in fn.body[:-1]
        ):
            continue
        bindings = _bindings(fn)
        if (
            bindings["self"] == bindings[record] == 1
            and not bindings[target]
            and not bindings[accessor]
            and not bindings[accessor.partition("_")[2]]
        ):
            calls[fn.name] = target
    direct = {name for name, target in calls.items() if target == accessor}
    return direct | {name for name, target in calls.items() if target in direct}


def lookup_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[Lookup, str]:
    """Index direct lookups, dotted lookups and their verified entry points."""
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
        tree = trees[link.caller.path]
        if not (wrapper := _wrapper(catalog, link, tree)):
            continue
        arity, cls, owner = wrapper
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
            result[Lookup(link)] = target.path
        elif (
            (helper := _walk(fn))
            and bindings[helper] == 1
            and (sub := _function(catalog, module, target.path, helper))
            and _choice(sub, arity)
        ):
            result[Lookup(link)] = result[Lookup(link, True)] = target.path
            for name in _operations(catalog, tree, cls, owner, link.caller.name, arity):
                result[Lookup(link, True, name)] = target.path
    return result

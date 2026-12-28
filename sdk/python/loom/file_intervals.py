"""Match interval questions to version checks or configurable validator bounds."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from hashlib import sha256
from typing import TYPE_CHECKING

from loom.file_intent import sentences
from loom.file_lookups import _body, _params
from loom.file_selection import _OTHER_INTENT
from loom.file_validators import _attr, _bindings, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog, _Declaration

_NUMBER = r"(?:0|[1-9][0-9]{0,3})"
_VERSION = rf"({_NUMBER})\.({_NUMBER})"
_REQUEST = re.compile(
    rf"(?:Which|What|which|what) (?:check|branch|condition|guard) (?:in|inside) (\w+) "
    rf"(?:restricts|limits|bounds) (?:support for )?(?:({_NUMBER})[- ]bit )?"
    r"([A-Za-z][A-Za-z0-9_]*) "
    rf"to (?:([A-Za-z]+) )?{_VERSION} (and|through|to) {_VERSION}[?.]?"
)
_TUPLE = re.compile(r"[<>]\s*\(\s*\d+\s*,\s*\d+\s*\)")

_SIDES = {
    **dict.fromkeys(("low", "min", "lower", "minimum"), "lower"),
    **dict.fromkeys(("high", "max", "upper", "maximum"), "upper"),
}
_LIMIT = r"(?:bound|boundary|limit|endpoint)"
_ENDPOINT = rf"(?:(?:upper|lower) {_LIMIT}|maximum|minimum)"
_CHECK = r"(?:check|comparison|condition|guard)"
_ASK = (
    r"(?i:(?:show (?:me )?the|find the|locate the|point me to the|where is the|which|what) "
    rf"{_CHECK})"
)
_NAME = r"(?P<name>[A-Za-z_]\w*)"
_OUTCOME = r"(?P<outcome>rules out|rejects|excludes|accepts|allows|includes)"
_ACCEPTS = {"accepts", "allows", "includes", "passes"}
_VALUE = r"(?P<value>(?i:an?|the) [a-z]+|values?|inputs?)"
_AT = r"(?:(?:right |exactly )?(?:on|at)|equal to)"
_BOUND = rf"{_VALUE} {_AT} the (?P<endpoint>{_ENDPOINT})"
_SETTING = (
    r"(?:when|if|with) (?P<setter>(?:I|we) set )?(?P<option>[a-z]+_(?:in|ex)clusive)"
    r"(?(setter) to |(?: (?:is |is set to |set to )| *= *))(?P<setting>[Tt]rue|[Ff]alse)"
)
_BOUNDARY = re.compile(rf"{_ASK} (?i:in|inside) {_NAME} (?:that )?{_OUTCOME} {_BOUND} {_SETTING}")
_ACTION = re.compile(rf"{_NAME} {_OUTCOME} {_BOUND} {_SETTING}")
_RESULT = re.compile(
    rf"{_BOUND} (?P<outcome>fails|passes) (?:an?|the) {_NAME} "
    rf"(?:check|validator|validation) {_SETTING}"
)
_REFERENCE = re.compile(rf"{_ASK} (?:that )?{_OUTCOME} (?:equality|{_VALUE} {_AT} that {_LIMIT})")


def names_boundary(query: str) -> bool:
    """A flag and a boundary in prose cannot prove which side rejects equality."""
    if "_inclusive" not in query and "_exclusive" not in query:
        return False
    if re.search(rf"\b(?:upper|lower) {_LIMIT}\b", query) and re.search(
        rf"\b{_CHECK} (?:in|inside) ", query, re.I
    ):
        return True
    # An identifier ending in "exclusive" need not be a validator option.
    return (
        bool(re.search(rf"\b{_ENDPOINT}\b", query))
        and bool(re.search(rf"\b{_ASK}\b", query, re.I))
        and bool(re.search(rf"\b{_SETTING}\b", query, re.I))
    )


def _members(
    catalog: FileCatalog, name: str
) -> tuple[_Declaration, _Declaration, _Declaration] | None:
    owners = catalog._owners.get(name, ())
    if len(owners) != 1 or owners[0].kind != "class":
        return None
    owner = owners[0]
    if (
        owner.tier != "treesitter"
        or not owner.path.endswith(".py")
        or owner.qualified != owner.path[:-3].replace("/", ".") + "::" + name
    ):
        return None
    methods = []
    for method in ("__init__", "__call__"):
        rows = catalog._matches(name + "." + method)
        if len(rows) != 1 or rows[0].kind not in ("function", "method"):
            return None
        row = rows[0]
        if (
            row.tier != owner.tier
            or row.path != owner.path
            or row.qualified != owner.qualified + "::" + method
        ):
            return None
        methods.append(row)
    return owner, methods[0], methods[1]


def _boundary_key(owner: str, option: str) -> bytes:
    return sha256(f"{owner}\0{option}".encode()).digest()


def _comparison(query: str) -> re.Match[str] | None:
    parts = sentences(query)
    if not parts or len(parts) > 2 or not query.isascii() or _OTHER_INTENT.search(query):
        return None
    claim = parts[0].text
    # An initial condition qualifies the same single comparison.
    if claim.startswith(("With ", "When ", "If ")):
        condition, comma, claim = claim.partition(", ")
        if not comma or not claim:
            return None
        claim += " " + condition[:1].lower() + condition[1:]
    if len(parts) == 1:
        return _BOUNDARY.fullmatch(claim)
    if parts[0].asked or not (ask := _REFERENCE.fullmatch(parts[1].action)):
        return None
    report = _ACTION.fullmatch(claim) or _RESULT.fullmatch(claim)
    if not report or (report["outcome"] in _ACCEPTS) != (ask["outcome"] in _ACCEPTS):
        return None
    if ask["value"] and ask["value"].split()[-1] != report["value"].split()[-1]:
        return None
    return report


def _boundary_request(catalog: FileCatalog, query: str) -> bytes | None:
    if not (m := _comparison(query)):
        return None
    name, option = m["name"], m["option"]
    bound, _, mode = option.rpartition("_")
    accepts = (m["setting"].lower() == "true") == (mode == "inclusive")
    if (
        _SIDES.get(bound) != _SIDES[m["endpoint"].split()[0]]
        or accepts != (m["outcome"] in _ACCEPTS)
        or option in catalog._owners
        or not _members(catalog, name)
    ):
        return None
    return _boundary_key(name, option)


def _key(name: str, variant: str, low: tuple[int, int], high: tuple[int, int]) -> bytes:
    return sha256(f"{name}\0{variant}\0{low}\0{high}".encode()).digest()


def interval_request(catalog: FileCatalog, query: str) -> bytes | None:
    if len(query) > 256:
        return None
    if not (m := _REQUEST.fullmatch(query)):
        return _boundary_request(catalog, query) if names_boundary(query) else None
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


def _rejection(step: ast.stmt, value: str) -> str:
    """Both arms compare the unmodified argument to the same configured bound."""
    match step:
        case ast.If(
            ast.BoolOp(
                ast.And(),
                [
                    ast.Compare(limit, [ast.IsNot()], [ast.Constant(None)]),
                    ast.IfExp(
                        flag, ast.Compare(left, [first], [a]), ast.Compare(right, [second], [b])
                    ),
                ],
            ),
            [*prefix, ast.Raise(ast.Name() | ast.Call())],
            [],
        ):
            bound, option = _attr(limit), _attr(flag)
            if (
                bound not in _SIDES
                or option not in (bound + "_inclusive", bound + "_exclusive")
                or _attr(a) != bound
                or _attr(b) != bound
                or _name(left) != value
                or _name(right) != value
            ):
                return ""
            match prefix:
                case [] | [ast.Assign([ast.Name()])]:
                    pass
                case _:
                    return ""
            # An inclusive endpoint permits equality, so its failure test is strict.
            ops = (ast.Lt, ast.LtE) if _SIDES[bound] == "lower" else (ast.Gt, ast.GtE)
            if option.endswith("_exclusive"):
                first, second = second, first
            if (type(first), type(second)) == ops:
                return option
    return ""


def _plain_fields(module: ast.Module, name: str, fields: set[str], assigned: Counter[str]) -> bool:
    """Follow a single local base chain. A descriptor can intercept a direct store."""
    hooks = {
        "__getattribute__",
        "__getattr__",
        "__setattr__",
        "__new__",
        "__init_subclass__",
        "__bases__",
    }
    protected = fields | hooks
    if assigned.keys() & protected:
        return False
    for stmt in reversed(module.body):
        match stmt:
            case ast.ClassDef() if stmt.name == name:
                writes = _bindings(stmt)
                # An annotation without a value does not install a descriptor.
                for member in stmt.body:
                    if isinstance(member, ast.AnnAssign) and member.value is None:
                        writes[_name(member.target)] -= 1
                if stmt.keywords or stmt.decorator_list or any(writes[key] for key in protected):
                    return False
                if not stmt.bases:
                    return True
                if len(stmt.bases) != 1 or not (name := _name(stmt.bases[0])):
                    return False
                if name == "object" and not assigned[name]:
                    return True
                if assigned[name] != 1:
                    return False
            case ast.ImportFrom(module="abc", level=0):
                if any(a.name == "ABC" and (a.asname or a.name) == name for a in stmt.names):
                    return True
    return False


def _initialized(owner: ast.ClassDef, init: ast.FunctionDef, fields: set[str]) -> bool:
    args = init.args
    params = [a.arg for a in (*args.args, *args.kwonlyargs)]
    if args.vararg or args.kwarg or len(params) != len(set(params)) or not fields.issubset(params):
        return False
    stored = set()
    for step in _body(init):
        match step:
            case ast.Assign([ast.Attribute(ast.Name("self"), field)], expr):
                if field.startswith("__"):
                    return False
                if field in fields and _name(expr) == field:
                    stored.add(field)
            case _:
                return False
        # Formatting an error message may read the same flags.
        for node in ast.walk(expr):
            match node:
                case ast.Call(ast.Attribute(_, "format")):
                    continue
                case ast.NamedExpr() | ast.Call():
                    return False
    writes = Counter(
        node.attr
        for node in ast.walk(owner)
        if isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load)
    )
    return stored == fields and all(writes[field] == 1 for field in fields)


def _validator(
    catalog: FileCatalog, module: ast.Module, name: str, path: str, assigned: Counter[str]
) -> set[bytes]:
    rows = _members(catalog, name)
    if not rows or rows[0].path != path:
        return set()
    owner, constructor, method = rows
    init, check = _member(module, owner, constructor), _member(module, owner, method)
    if not init or not check:
        return set()
    cls, fn = check
    params, body = _params(fn), _body(fn)
    if len(params) != 2 or not 2 <= len(body) <= 3:
        return set()
    writes = _bindings(fn)
    if any(writes[param] != 1 for param in params):
        return set()
    if not isinstance(body[-1], ast.Return) or _name(body[-1].value) != params[1]:
        return set()
    options = [_rejection(step, params[1]) for step in body[:-1]]
    bounds = {option.partition("_")[0] for option in options}
    if not all(options) or len({_SIDES[b] for b in bounds}) != len(options):
        return set()
    fields = bounds.union(options)
    if not _plain_fields(module, name, fields, assigned) or not _initialized(cls, init[1], fields):
        return set()
    return {_boundary_key(name, option) for option in options}


def _validator_files(catalog: FileCatalog, sources: Mapping[str, str]) -> dict[str, set[str]]:
    """Bound the extra parses independently of the version checks."""
    calls = catalog._owners.get("__call__", ())
    paths = {row.path for row in calls if row.path in sources}
    paths = {p for p in paths if "_inclusive" in sources[p] or "_exclusive" in sources[p]}
    if sum(len(sources[p]) for p in paths) > 256 * 1024:
        return {}
    candidates: dict[str, set[str]] = {}
    for row in calls:
        if row.path in paths:
            name = row.qualified.rpartition("::")[0].rpartition("::")[2]
            candidates.setdefault(row.path, set()).add(name)
    return candidates if sum(map(len, candidates.values())) <= 32 else {}


def _patches_attributes(module: ast.Module) -> bool:
    # Dynamic writes have no attribute store for _bindings to count.
    for node in ast.walk(module):
        match node:
            case ast.Call(
                ast.Name("setattr" | "delattr") | ast.Attribute(_, "setattr" | "delattr")
            ):
                return True
    return False


def interval_sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[bytes, str]:
    result = {}
    budget = 512 * 1024
    candidates = _validator_files(catalog, sources)
    for path, source in sources.items():
        versions = " or " in source and _TUPLE.search(source)
        if versions:
            budget -= len(source)
            if budget < 0:
                return {}
        elif path not in candidates:
            continue
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, OverflowError, RecursionError):
            continue
        module = trees[path]
        assigned = _bindings(module)
        if assigned["*"]:
            continue
        if (
            path in candidates
            and not (assigned["__init__"] or assigned["__call__"])
            and not _patches_attributes(module)
        ):
            for name in candidates[path]:
                if assigned[name] == 1:
                    result.update(
                        dict.fromkeys(_validator(catalog, module, name, path, assigned), path)
                    )
        if not versions:
            continue
        for fn in module.body:
            if not isinstance(fn, ast.FunctionDef) or assigned[fn.name] != 1:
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

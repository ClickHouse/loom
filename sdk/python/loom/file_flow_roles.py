"""Check operations on a helper's return and how an imported result is consumed."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING, NamedTuple

from loom import file_stream_sizes
from loom.file_intent import LocationPair, paired_locations, simple_report
from loom.file_lookups import _assigned, _body
from loom.file_selection import _EXCLUSION
from loom.file_validators import _bindings, _digest, _name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from loom.file_links import Link

_QUOTES = re.compile(r"[Ww]here are (?:the )?(?:surrounding )?quotes (?:removed|stripped)")
_QUOTED_VALUE = re.compile(
    r"^(?:[Aa]n?|[Tt]he|[Oo]ur|[Mm]y) [A-Za-z]+(?: [a-z]+)? "
    r"(?:contains?|includes?|sets?|holds?|carries|sends?|provides?|uses?|has|supplies|receives?) "
    r"(?:a |the )?quoted ([a-z]+)"
    r"(?: in (?:the |an? )?(?:([a-z]+) )?(?i:header|field|value|format|body|record|content-type))?"
)
_FORWARD = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) constructor (?:pass|forward) "
    r"(?:that|this|the) (?:value|result) (?:as an argument )?to (?:the )?([a-z]+)"
)
_PARAMETER = re.compile(
    r"[Ww]here is (?:the )?([a-z]+) (?:parameter|field) (?:read|extracted|parsed) "
    r"from (?:the )?([a-z]+) bytes"
)
_KEYWORD = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:constructor|initialization) "
    r"(?:feed|pass|forward) (?:the|that|this) (?:result|value) (?:directly )?"
    r"(?:as|into) (?:an? |the )?(?:keyword|named) argument (?:for|to) "
    r"(?:the )?([a-z]+) (encoding|decoding|encoder|decoder)"
)
_LOOKUP = re.compile(
    r"(?:[Aa]n?|[Tt]he|[Mm]y|[Oo]ur) (?:[a-z]+ ){1,2}(?:(?:must|should|can) )?"
    r"(?:reuses?|keeps?|preserves?|uses?) (?:a|the) ([a-z]+) "
    r"(?:supplied|provided|specified|set) in ([A-Za-z]+(?:-[A-Za-z]+)+)"
)
_SUM = re.compile(
    r"[Ww]here are (?:the )?([a-z]+(?:, [a-z]+){0,4},? and [a-z]+) "
    r"(?:combined|summed|added) into an integer total"
)
_DIVIDE = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:scale|convert) (?:it|that total|the result) "
    r"to (?:the )?(?:configured |selected )?([a-z]+)"
)
_CALLBACK = re.compile(
    r"[Ww]here does (?:a|the) (?:callback|hook)'s (?:return value|result) replace (?:the )?([a-z]+)"
)
_CONSUME = re.compile(
    r"[Ww]here does (?:the )?([a-z]+) (?:iterate|loop over) "
    r"(?:that|those|the|its) ([a-z]+) to (?:collect|extract|gather) ([a-z]+)"
)
_RESTRICTED = re.compile(
    r"\b(?:no|not|never|neither|nor|omit(?:s|ted)?|absent|only|without|unless|before|after|except|additional|"
    r"against|above|over|at|near|beneath|below|underneath|within|inside|outside|under|"
    r"other|first|last|different|separate|second|also|instead|alternate|elsewhere|"
    r"paths?|files?|repos?|repositor(?:y|ies)|modules?|branches|branch|tag|version|commit|"
    r"directories|directory|folders?|packages?|revisions?|fork|main|from|another|checkout|want|"
    r"cannot|missing|lacks?|requested|needed|requires?)\b|n['’]t\b",
    re.I,
)
_MEDIA = re.compile(r"\b(?:application|audio|image|multipart|text|video)/[a-z][a-z-]*\b")


class Use(NamedTuple):
    operation: str
    inputs: frozenset[bytes]
    owner: frozenset[bytes]
    action: bytes
    member: bytes = b""
    media: frozenset[bytes] = frozenset()
    qualifiers: frozenset[bytes] = frozenset()
    lookups: frozenset[bytes] = frozenset()


class Request(NamedTuple):
    operation: str
    inputs: frozenset[bytes]
    owner: bytes
    action: bytes
    member: bytes = b""
    media: bytes = b""
    qualifier: bytes = b""
    lookup: bytes = b""

    def candidate(self, link: Link) -> bool:
        return (
            link.kind == "calls"
            and link.target.path.endswith(".py")
            and link.caller.path != link.target.path
            and link.target.kind == "function"
            and (self.operation != "forward" or link.caller.name == "__init__")
        )

    def matches(self, use: Use) -> bool:
        return (
            self.operation == use.operation
            and self.inputs == use.inputs
            and self.owner in use.owner
            and self.action == use.action
            and self.member == use.member
            and (not self.media or self.media in use.media)
            and (not self.lookup or self.lookup in use.lookups)
            and (not self.qualifier or self.qualifier in use.qualifiers)
        )


def request(query: str, pair: LocationPair) -> Request | None:
    if size := file_stream_sizes.request(pair):
        field, rendered = size
        return Request("measure", frozenset({_digest(field)}), _digest(field), _digest(rendered))
    report = pair.report
    if not report or _EXCLUSION.search(query) or _RESTRICTED.search(report):
        return None
    if parameter := _PARAMETER.fullmatch(pair.first):
        key = _LOOKUP.fullmatch(report)
        target = _KEYWORD.fullmatch(pair.second)
        if (
            not key
            or not target
            or not simple_report(report)
            or re.search(
                r"\b(?:in|on|from|via|by|of|for|per|and|or|with|as|using|except)\b",
                report[: key.start(1)],
                re.I,
            )
            or (
                key[1] not in {parameter[1], "parameter", "field", "value"}
                and (key[1], parameter[1]) != ("delimiter", "boundary")
            )
            or any(_RESTRICTED.search(role) for role in (*parameter.groups(), *target.groups()))
        ):
            return None
        action = "encoder" if target[3].startswith("encod") else "decoder"
        return Request(
            "forward",
            frozenset({_digest(parameter[1])}),
            _digest(target[1]),
            _digest(action),
            lookup=_digest(f"{parameter[2]}:{key[2].lower()}:{target[2]}"),
        )
    if _QUOTES.fullmatch(pair.first) and (target := _FORWARD.fullmatch(pair.second)):
        # A media type can be part of the report. Require the helper to
        # check it, leaving any other slash for the location parser.
        media = _MEDIA.search(report)
        if media:
            report = report[: media.start()] + "format" + report[media.end() :]
        # End the field at a known header phrase or the end of the report.
        # Taking the first word alone could mistake a compound field for it.
        if (quoted := _QUOTED_VALUE.fullmatch(report)) and simple_report(report):
            return Request(
                "forward",
                frozenset({_digest(quoted[1])}),
                _digest(target[1]),
                _digest(target[2]),
                media=_digest(media[0]) if media else b"",
                qualifier=(
                    _digest(quoted[2])
                    if quoted[2] and (not media or quoted.start(2) != media.start())
                    else b""
                ),
            )
        return None
    if not simple_report(report) or re.search(r"\b(?:at|in|from|via)\b", report, re.I):
        return None
    if (total := _SUM.fullmatch(pair.first)) and (scale := _DIVIDE.fullmatch(pair.second)):
        names = re.split(r",? and |, ", total[1])
        if len(set(names)) == len(names) and not set(names).isdisjoint(report.lower().split()):
            return Request(
                "scale", frozenset(map(_digest, names)), _digest(scale[1]), _digest(scale[2])
            )
    if (replace := _CALLBACK.fullmatch(pair.first)) and (use := _CONSUME.fullmatch(pair.second)):
        if {replace[1], use[2]} <= set(report.lower().split()):
            return Request(
                "replace",
                frozenset({_digest(replace[1])}),
                _digest(use[1]),
                _digest(use[3]),
                _digest(use[2]),
            )
    return None


_ROLES = (
    (_PARAMETER, _KEYWORD),
    (_QUOTES, _FORWARD),
    (_SUM, _DIVIDE),
    (_CALLBACK, _CONSUME),
)


def requested(query: str) -> bool:
    """Both questions can fit one flow while their operands or the report disagree."""
    pair = paired_locations(query)
    return pair is not None and any(
        first.fullmatch(pair.first) and second.fullmatch(pair.second) for first, second in _ROLES
    )


def package_names(source: str) -> frozenset[str]:
    """A package attribute can intercept a from-import before the submodule loads."""
    if not source:
        return frozenset()
    if len(source) > 16384:
        return frozenset({"*"})
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return frozenset({"*"})
    return frozenset(_bindings(tree))


def module_import(tree: ast.Module, link: Link, sources: Mapping[str, str]) -> str:
    """A module attribute must name the linked module, including the import root."""
    path = link.target.path[:-3]
    directory, _, module = path.rpartition("/")
    caller = link.caller.path.rpartition("/")[0]
    if not directory or module == "__init__":
        return ""
    for node in tree.body:
        if not isinstance(node, ast.ImportFrom) or not any(
            a.name == module and not a.asname for a in node.names
        ):
            continue
        if node.level:
            if node.level != 1 or node.module or directory != caller:
                return ""
        else:
            if not node.module:
                return ""
            package = node.module.replace(".", "/")
            if directory not in {package, "src/" + package}:
                return ""
            root = package.partition("/")[0]
            other = "src/" + root if directory == package else root
            if other + ".py" in sources or any(p.startswith(other + "/") for p in sources):
                return ""
        return module
    return ""


def _positive(factor: ast.expr) -> bool:
    return isinstance(factor, ast.Constant) and type(factor.value) is int and factor.value > 0


def _weight(factor: ast.expr) -> bool:
    return _positive(factor) or (
        isinstance(factor, ast.BinOp)
        and isinstance(factor.op, ast.Mult)
        and _positive(factor.left)
        and _positive(factor.right)
    )


def _integer_inputs(expr: ast.expr, param: str) -> frozenset[bytes]:
    """Accept a sum of fields with positive integral weights, all on the same object."""
    fields = set()
    pending = [expr]
    while pending:
        value = pending.pop()
        match value:
            case ast.Attribute(ast.Name(name), attr) if name == param and attr not in fields:
                fields.add(attr)
            case ast.BinOp(left, ast.Add(), right):
                pending.extend((left, right))
            case ast.BinOp(left, ast.Mult(), right):
                if _weight(left):
                    pending.append(right)
                elif _weight(right):
                    pending.append(left)
                else:
                    return frozenset()
            case _:
                return frozenset()
    return frozenset(map(_digest, fields))


def _scale(
    fn: ast.FunctionDef, helper: ast.FunctionDef, call: ast.Call, owner: frozenset[bytes]
) -> Use | None:
    match _body(helper):
        case [ast.Return(ast.BinOp() as value)] if _name(helper.returns) == "int":
            pass
        case _:
            return None
    if (
        len(helper.args.args) != 1
        or len(call.args) != 1
        or call.keywords
        or _name(call.args[0]) not in {arg.arg for arg in (*fn.args.args[1:], *fn.args.kwonlyargs)}
    ):
        return None
    inputs = _integer_inputs(value, helper.args.args[0].arg)
    steps = _body(fn)
    if len(inputs) < 2 or len(steps) < 3:
        return None
    if len(steps) > 3:
        match steps[:-3]:
            case [
                ast.If(
                    ast.Compare(ast.Name(arg), [ast.Is()], [ast.Constant(None)]),
                    [ast.Return(ast.Constant(None))],
                    [],
                )
            ] if arg == _name(call.args[0]):
                pass
            case _:
                return None
    total, first = _assigned(steps[-3])
    divisor, second = _assigned(steps[-2])
    if first != call or not total or not divisor or total == divisor:
        return None
    match second, steps[-1]:
        case (
            ast.Subscript(
                ast.Attribute(ast.Name("self"), _), ast.Attribute(ast.Name("self"), setting)
            ),
            ast.Return(ast.BinOp(ast.Name(a), ast.Div(), ast.Name(b))),
        ) if a == total and b == divisor:
            return Use("scale", inputs, owner, _digest(setting))
    return None


def _literal(expr: ast.expr) -> str:
    if isinstance(expr, ast.Constant):
        if isinstance(expr.value, str) and expr.value.isascii():
            return expr.value
        if isinstance(expr.value, bytes) and expr.value.isascii():
            return expr.value.decode("ascii")
    return ""


def _media(steps: list[ast.stmt], param: str) -> frozenset[bytes]:
    """Credit only a required prefix checked before any value can be returned."""
    match steps[0]:
        case ast.If(check, [ast.Return(ast.Constant(None))], []):
            match check:
                case ast.BoolOp(ast.Or(), [ast.UnaryOp(ast.Not(), ast.Name(name)), required]) if (
                    name == param
                ):
                    check = required
            match check:
                case ast.UnaryOp(
                    ast.Not(), ast.Call(ast.Attribute(ast.Name(src), "startswith"), [arg], [])
                ) if src == param:
                    if prefix := _literal(arg):
                        return frozenset({_digest(prefix)})
    return frozenset()


def _trimmed(expr: ast.expr, name: str) -> bool:
    match expr:
        case ast.Call(ast.Attribute(ast.Name(obj), "strip"), [], []):
            return obj == name
    return False


def _field(body: list[ast.stmt], item: str, key: str, delimiter: str, *, builtin_len: bool) -> bool:
    """A field guard and the slice must refer to the same prefix on the same item."""
    match body:
        case [
            ast.If(
                ast.Call(ast.Attribute(receiver, "startswith"), [prefix], []),
                [
                    ast.Return(
                        ast.Call(
                            ast.Attribute(
                                ast.Subscript(base, ast.Slice(start, None, None)), "strip"
                            ),
                            [chars],
                            [],
                        )
                    )
                ],
                [],
            )
        ]:
            pass
        case _:
            return False
    if _literal(prefix) != key + "=" or _literal(chars) not in ('"', "'"):
        return False
    # Splitting must leave the field prefix and its opening quote intact.
    if delimiter in key + "=" + _literal(chars):
        return False
    match receiver:
        case ast.Call(ast.Attribute(value, "lower"), [], []):
            receiver = value
    if not (
        (_name(receiver) == item == _name(base))
        or (_trimmed(receiver, item) and _trimmed(base, item))
    ):
        return False
    match start:
        case ast.Constant(width):
            return type(width) is int and width == len(key) + 1
        case ast.Call(ast.Name("len"), [arg], []):
            return builtin_len and _literal(arg) == _literal(prefix)
    return False


def _strips(
    helper: ast.FunctionDef,
    param: str,
    key: str,
    *,
    builtin_len: bool,
    encoded: bool,
    isolated: bool,
) -> frozenset[bytes] | None:
    """Check a returned value on the input itself or a named part of the input."""
    steps = _body(helper)
    # The prefix, separator and quotes all operate on the same input.
    literal_types = {
        type(node.value)
        for step in steps
        for node in ast.walk(step)
        if isinstance(node, ast.Constant) and isinstance(node.value, str | bytes)
    }
    if len(literal_types) != 1 or (encoded and bytes not in literal_types):
        return None
    media = _media(steps, param)
    if media:
        steps = steps[1:]
    if (
        steps
        and isinstance(steps[-1], ast.Return)
        and (
            steps[-1].value is None
            or (isinstance(steps[-1].value, ast.Constant) and steps[-1].value.value is None)
        )
    ):
        steps = steps[:-1]
    separator = ""
    match steps:
        case [ast.If(ast.Compare(token, [ast.In()], [ast.Name(name)]), body, [])] if name == param:
            separator = _literal(token)
            if not separator:
                return None
            steps = body
    match steps:
        case [ast.Return(ast.Call(ast.Attribute(receiver, "strip"), [chars], []))]:
            if (
                not separator
                and not media
                and isolated
                and key in param.split("_")
                and (_name(receiver) == param or _trimmed(receiver, param))
                and _literal(chars) in ('"', "'")
            ):
                return media
        case [
            ast.For(
                ast.Name(item),
                ast.Call(ast.Attribute(ast.Name(name), "split"), [sep], []),
                body,
                [],
            )
        ] if name == param and item != param:
            if (
                (delimiter := _literal(sep))
                and (not separator or separator == delimiter)
                and _field(body, item, key, delimiter, builtin_len=builtin_len)
            ):
                return media
    return None


def _ordinary(tree: ast.Module, name: str, count: int) -> bool:
    """Do not infer an operation from a name replaced in the caller's module."""
    if not count:
        return True
    return count == 1 and any(
        isinstance(node, ast.ImportFrom)
        and any(item.name == name and not item.asname for item in node.names)
        for node in tree.body
    )


def _stops(step: ast.stmt) -> bool:
    """Only continue past a branch if a supported arm can reach the next statement."""
    if isinstance(step, ast.If):
        if isinstance(step.test, ast.Constant):
            return True
        # Treat nested control flow, including an elif chain, as unverified.
        return all(
            any(
                not isinstance(stmt, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Pass, ast.AugAssign))
                for stmt in arm
            )
            for arm in (step.body, step.orelse)
        )
    return not isinstance(step, (ast.Expr, ast.Assign, ast.AnnAssign, ast.Pass, ast.AugAssign))


def _aliases(value: ast.expr, receivers: set[ast.AST] | None = None) -> Iterator[str]:
    """Track possible owners even in nested expressions and type casts."""
    pending = [value]
    while pending:
        expr = pending.pop()
        match expr:
            case ast.Name(name):
                if receivers is not None:
                    receivers.add(expr)
                yield name
            case ast.Tuple(items) | ast.List(items) | ast.Set(items):
                pending.extend(items)
            case ast.BoolOp(_, values) | ast.Dict(_, values):
                pending.extend(values)
            case ast.IfExp(_, yes, no):
                pending.extend((yes, no))
            case ast.Call(ast.Name("cast") | ast.Attribute(_, "cast"), [_, source], _):
                pending.append(source)
            case ast.Call(ast.Name("super"), [_, target], []):
                pending.append(target)
            case ast.Call(ast.Name("super"), [], []):
                yield "self"


def _instance_field(key: ast.expr | None) -> str:
    if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value != "__dict__":
        return key.value
    return ""


def _instance_access(node: ast.AST, receivers: set[ast.AST]) -> tuple[tuple[str, str], ...]:
    """A field can be replaced or exposed through reflection and instance dictionaries."""
    key: ast.expr | None
    match node:
        case ast.Call(
            ast.Attribute(
                owner, "__setattr__" | "__delattr__" | "__getattribute__" as action
            ) as setter,
            [key, *tail],
            _,
        ) if len(tail) == (1 if action == "__setattr__" else 0):
            receivers.add(setter)
        case ast.Call(
            ast.Name("setattr" | "delattr" | "getattr")
            | ast.Attribute(_, "__setattr__" | "__delattr__" | "__getattribute__"),
            [owner, key, *_],
            _,
        ):
            pass
        case ast.Subscript(
            (ast.Attribute(owner, "__dict__") | ast.Call(ast.Name("vars"), [owner], [])) as fields,
            key,
            ast.Store() | ast.Del(),
        ):
            receivers.add(fields)
        case ast.Call(ast.Name("vars"), [owner], []) | ast.Attribute(
            owner, "__dict__" | "__setattr__" | "__delattr__" | "__getattribute__"
        ) if node not in receivers:
            key = None
        case _:
            return ()
    field = _instance_field(key)
    return tuple((name, field) for name in _aliases(owner, receivers))


def _invalidated(
    node: ast.AST,
    parameters: frozenset[str],
    initializers: dict[ast.Attribute, ast.Name],
    receivers: set[ast.AST],
) -> tuple[str, str] | None:
    """Only trust a direct lookup on an input with no competing source."""
    # Parents mark safe receivers before ast.walk reaches a possible alias.
    for name, field in _instance_access(node, receivers):
        if name == "self":
            return field, ""
    if isinstance(node, ast.Attribute) and _name(node.value) == "self":
        receivers.add(node.value)
    match node:
        case ast.Expr(ast.Call(_, args, _)):
            # Passing the instance as an argument to a standalone call
            # does not bind a second name to it in the constructor.
            receivers.update(arg for arg in args if _name(arg) == "self")
        case ast.Name("self") if node not in receivers:
            return "", ""
        case ast.Call(
            ast.Attribute(ast.Attribute(ast.Name("self"), attr) as obj, "get"), _, _
        ) | ast.Subscript(ast.Attribute(ast.Name("self"), attr) as obj, _, ast.Load()) if (
            attr != "__dict__"
        ):
            receivers.add(obj)
        case ast.Call(
            ast.Attribute(ast.Attribute(ast.Name("self"), attr) as obj, "pop"), [key, *_], _
        ) | ast.Subscript(
            ast.Attribute(ast.Name("self"), attr) as obj, key, ast.Del() | ast.Store()
        ):
            receivers.add(obj)
            if attr == "__dict__":
                return _instance_field(key), ""
            return attr, _literal(key).lower()
        case ast.Attribute(ast.Name("self"), attr, ast.Load()) if node not in receivers:
            return attr, ""
        case ast.Assign([ast.Attribute(ast.Name("self"), _) as target], value) | ast.AnnAssign(
            ast.Attribute(ast.Name("self"), _) as target, _, value
        ):
            # Accept a directly wrapped input. Other assignments can alias
            # an arbitrary mutable object, even if the local later changes.
            match value:
                case ast.Call(ast.Name(), [ast.Name(name) as reference], []) if name in parameters:
                    initializers[target] = reference
        case ast.Attribute(ast.Name("self"), attr, ast.Store() | ast.Del()):
            if node not in initializers:
                return attr, ""
    return None


class _Lookup(NamedTuple):
    name: str = ""
    source: str = ""
    key: str = ""


def _assigned_calls(
    body: list[ast.stmt], cleared: dict[tuple[str, str], int], missing: str = ""
) -> Iterator[tuple[ast.Call, str, _Lookup]]:
    """Only use a lookup immediately preceding an assignment in the same block."""
    lookup = _Lookup()
    for step in body:
        match step:
            case ast.Assign(_, ast.Call() as call) | ast.AnnAssign(_, _, ast.Call() as call):
                yield call, missing, lookup
            case ast.If(ast.Compare(ast.Name(name), [ast.Is()], [ast.Constant(None)]), yes, _) if (
                not missing
            ):
                yield from _assigned_calls(yes, cleared, name)
        if _stops(step) or (
            isinstance(step, ast.If)
            and any(isinstance(n, (ast.Return, ast.Raise)) for n in ast.walk(step))
        ):
            return
        dest, value = _assigned(step)
        match value:
            case ast.Call(
                ast.Attribute(ast.Attribute(ast.Name("self"), source), "get"),
                [ast.Constant(str(key))],
                [],
            ) if key and key.isascii():
                field = key.lower()
                unavailable = any(
                    cleared.get(location, step.lineno + 1) <= step.lineno
                    for location in (("", ""), (source, ""), (source, field))
                )
                lookup = _Lookup() if unavailable else _Lookup(dest, source, field)
            case _:
                lookup = _Lookup()


class Frame(NamedTuple):
    function: ast.FunctionDef
    initializers: dict[ast.Attribute, ast.Name]
    calls: dict[tuple[str, str], ast.Call | None]
    forwarded: dict[ast.Call, tuple[ast.Call, str, str, _Lookup]]
    parameters: frozenset[str]
    attribute_writes: dict[str, int]


def frame(fn: ast.FunctionDef) -> Frame | None:
    """Index direct calls and the receiver of a forwarded value once per caller."""
    calls: dict[tuple[str, str], ast.Call | None] = {}
    parameters = frozenset(a.arg for a in (*fn.args.args[1:], *fn.args.kwonlyargs))
    attribute_writes: dict[str, int] = {}
    cleared: dict[tuple[str, str], int] = {}
    initializers: dict[ast.Attribute, ast.Name] = {}
    receivers: set[ast.AST] = set()
    first: dict[str, ast.Name] = {}
    for node in ast.walk(fn):
        if fn.name == "__init__" and isinstance(node, ast.Name) and node.id in parameters:
            prev = first.get(node.id)
            if not prev or (node.lineno, node.col_offset) < (prev.lineno, prev.col_offset):
                first[node.id] = node
        if fn.name == "__init__" and (
            invalid := _invalidated(node, parameters, initializers, receivers)
        ):
            line = getattr(node, "lineno", 0)
            cleared[invalid] = min(cleared.get(invalid, line), line)
        if (
            isinstance(node, ast.Attribute)
            and not isinstance(node.ctx, ast.Load)
            and node.attr in parameters
        ):
            # The binding index counts attributes too. Assigning self.x
            # leaves the local parameter x unchanged.
            attribute_writes[node.attr] = attribute_writes.get(node.attr, 0) + 1
        if isinstance(
            node,
            (
                ast.NamedExpr,
                ast.Global,
                ast.Nonlocal,
                ast.Lambda,
                ast.Yield,
                ast.YieldFrom,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        ) or (isinstance(node, ast.FunctionDef) and node != fn):
            return None
        if not isinstance(node, ast.Call):
            continue
        match node.func:
            case ast.Name(name):
                key = "", name
            case ast.Attribute(ast.Name(obj), attr):
                key = obj, attr
            case _:
                continue
        calls[key] = None if key in calls else node
    forwarded = {}
    if fn.name == "__init__":
        # A wrapper needs the original input. A prior use may have
        # replaced it, emptied it or passed it to another object.
        for target, reference in initializers.items():
            if first.get(reference.id) is not reference:
                key = target.attr, ""
                cleared[key] = min(cleared.get(key, target.lineno), target.lineno)
        for call, missing, lookup in _assigned_calls(_body(fn), cleared):
            if _name(call.func):
                for kw in call.keywords:
                    if kw.arg and isinstance(kw.value, ast.Call):
                        forwarded[kw.value] = (call, kw.arg, missing, lookup)
    return Frame(fn, initializers, calls, forwarded, parameters, attribute_writes)


def _lookup_input(caller: Frame, missing: str, call: ast.Call, source: str) -> bool:
    """Require a single initialization on the path to the lookup."""
    targets = [t for t in caller.initializers if t.attr == source and t.lineno <= call.lineno]
    if len(targets) != 1 or caller.initializers[targets[0]].id == missing:
        return False
    body = caller.function.body
    for index, step in enumerate(body):
        if not step.lineno <= call.lineno <= (step.end_lineno or step.lineno):
            continue
        prefix = body[:index]
        if missing:
            # A local guard can alias the body. Count only bindings that
            # precede the guard, not writes to the result afterwards.
            if not isinstance(step, ast.If) or missing not in caller.parameters:
                return False
            scope = ast.Module(body=prefix, type_ignores=[])
            if _bindings(scope, namespace_only=True)[missing]:
                return False
            prefix.extend(item for item in step.body if item.lineno < call.lineno)
        for stmt in prefix:
            match stmt:
                case ast.Assign([target], _) | ast.AnnAssign(target, _):
                    if target is targets[0]:
                        return True
        return False
    return False


def _input(expr: ast.expr, caller: Frame, bindings: Mapping[str, int], lookup: str) -> bool:
    """Follow an unchanged argument or a guarded encoding of an earlier lookup."""
    match expr:
        case ast.Name(name):
            return name in caller.parameters and bindings.get(
                name
            ) == 1 + caller.attribute_writes.get(name, 0)
        case ast.IfExp(
            ast.Name(checked),
            ast.Call(ast.Attribute(ast.Name(value), "encode"), _, []),
            ast.Constant(None),
        ):
            return checked == value and bindings.get(value) == 1 and lookup == value
    return False


def _lookup_terms(
    missing: str,
    lookup: _Lookup,
    expr: ast.expr,
    call: ast.Call,
    owner: frozenset[bytes],
    caller: Frame,
    bindings: Mapping[str, int],
) -> frozenset[bytes]:
    """The named input and the destination must belong to the same nested call."""
    if not lookup.source or not isinstance(expr, ast.IfExp):
        return frozenset()
    if not _lookup_input(caller, missing, call, lookup.source):
        return frozenset()
    # The prior input check ties the encoding to the lookup. Exclude an
    # expression that can change the input before its bytes reach the helper.
    match expr.body:
        case ast.Call(_, [], []):
            pass
        case ast.Call(_, [ast.Attribute(ast.Attribute(ast.Name("self"), src), "encoding")], []) if (
            src == lookup.source
        ):
            pass
        case _:
            return frozenset()
    receiver = _name(call.func)
    _, separator, obj = receiver.partition("_")
    if not separator or not obj.isalpha():
        return frozenset()

    # An explicit argument takes precedence over a role inferred from
    # the function name. A separate body and content can differ.
    def available(kw: ast.keyword) -> bool:
        return (
            kw.arg != missing
            and _name(kw.value) == kw.arg
            and _input(kw.value, caller, bindings, "")
        )

    # Positional inputs and expansions cannot be bound without a signature.
    if call.args or any(
        kw.arg is None or (kw.arg == obj and not available(kw)) for kw in call.keywords
    ):
        return frozenset()
    if (
        _digest(obj) not in owner
        and obj != "body"
        and not any(kw.arg == obj for kw in call.keywords)
    ):
        return frozenset()
    destinations = {obj} - {"body"}
    if obj == "body" or _digest(obj) in owner:
        body = [kw for kw in call.keywords if kw.arg in ("body", "content")]
        if len(body) == 1 and available(body[0]):
            destinations.add("body")
    source = lookup.source.removesuffix("s")
    return frozenset(_digest(f"{source}:{lookup.key}:{d}") for d in destinations)


def _forward(
    caller: Frame,
    bindings: Mapping[str, int],
    helper: ast.FunctionDef,
    call: ast.Call,
    owner: frozenset[bytes],
    ordinary: Callable[[str], bool],
    *,
    builtin_len: bool,
) -> Use | None:
    if (
        call not in caller.forwarded
        or len(helper.args.args) != 1
        or len(call.args) + len(call.keywords) != 1
    ):
        return None
    param = helper.args.args[0].arg
    if call.keywords and call.keywords[0].arg != param:
        return None
    source = call.args[0] if call.args else call.keywords[0].value
    parent, field, missing, lookup = caller.forwarded[call]
    receiver = _name(parent.func)
    if not _input(source, caller, bindings, lookup.name):
        return None
    if (
        bindings.get(receiver)
        or not ordinary(receiver)
        or field not in helper.name.split("_")
        or missing
        and any(_name(n) == missing for n in ast.walk(source))
    ):
        return None
    # A receiver such as encode_message implements the encoder role.
    verb = receiver.partition("_")[0]
    if len(verb) < 3:
        return None
    media = _strips(
        helper,
        param,
        field,
        encoded=isinstance(source, ast.IfExp),
        isolated=isinstance(source, ast.Name) and field in source.id.split("_"),
        builtin_len=builtin_len and not _bindings(helper)["len"],
    )
    if media is None:
        return None
    # Use the helper's qualifier only when both names are generic and equal.
    if isinstance(source, ast.Name):
        name = source.id
    else:
        name = lookup.name if lookup.key == field else lookup.key.replace("-", "_")
    parts = name.split("_")
    qualifiers = (
        helper.name.split("_")
        if name in {"header", "field", "value", "body", "record"} and name == param
        else parts
    )
    return Use(
        "forward",
        frozenset({_digest(field)}),
        owner,
        _digest(verb.removesuffix("e") + "er"),
        media=media,
        lookups=_lookup_terms(missing, lookup, source, parent, owner, caller, bindings),
        qualifiers=frozenset(map(_digest, qualifiers)),
    )


def _replacement(helper: ast.FunctionDef) -> bool:
    """Check that a callback can replace the last argument before returning it."""
    steps = _body(helper)
    if len(steps) < 2 or not isinstance(steps[-1], ast.Return):
        return False
    result = _name(steps[-1].value)
    names = [arg.arg for arg in helper.args.args]
    if result not in names or _bindings(helper)[result] != 2:
        return False
    if len(names) != 3 or names[2] != result:
        return False
    key, handlers, _ = names
    setup = steps[:-2]
    if len(setup) == 2:
        match setup[0]:
            case ast.Assign(
                [ast.Name(dest)], ast.BoolOp(ast.Or(), [ast.Name(src), ast.Dict([], [])])
            ) if dest == src == handlers:
                setup = setup[1:]
            case _:
                return False
    match setup:
        case [
            ast.Assign(
                [ast.Name(collection)],
                ast.Call(ast.Attribute(ast.Name(name), "get"), [ast.Name(field)], []),
            )
        ] if name == handlers and field == key:
            pass
        case _:
            return False
    group = steps[-2]
    if isinstance(group, ast.If) and _name(group.test) == collection and not group.orelse:
        match group.body[:-1]:
            case []:
                pass
            case [
                ast.If(
                    ast.Call(ast.Name("hasattr"), [ast.Name(obj), ast.Constant("__call__")], []),
                    [ast.Assign([ast.Name(dest)], ast.List([ast.Name(src)]))],
                    [],
                )
            ] if dest == obj == src == collection:
                pass
            case _:
                return False
        group = group.body[-1]
    match group:
        case ast.For(
            ast.Name(item),
            ast.Name(source),
            [
                ast.Assign([ast.Name(out)], ast.Call(ast.Name(callback), [ast.Name(arg)], _)),
                ast.If(
                    ast.Compare(ast.Name(check), [ast.IsNot()], [ast.Constant(None)]),
                    [ast.Assign([ast.Name(write)], ast.Name(update))],
                    [],
                ),
            ],
            [],
        ) if (
            arg == result == write
            and out == check == update
            and item == callback
            and source == collection
            and len({result, item, out, source}) == 4
        ):
            return True
    return False


def _consumer(
    step: ast.stmt, value: str, writes: Mapping[str, int], ordinary: Callable[[str], bool]
) -> tuple[str, str] | None:
    checked = ""
    if isinstance(step, ast.If):
        match step:
            case ast.If(ast.Attribute(ast.Name(name), property_name), [loop], []) if name == value:
                checked = property_name
                step = loop
            case _:
                return None
    match step:
        case ast.For(
            ast.Name(item),
            ast.Attribute(ast.Name(record), member),
            [
                ast.Expr(
                    ast.Call(
                        ast.Name(function), [ast.Attribute(ast.Name("self"), output), *args], []
                    )
                )
            ],
            [],
        ) if record == value and (not checked or checked == member) and item != value:
            op, *parts = function.split("_")
            if (
                not writes.get(function)
                and ordinary(function)
                and op in {"read", "extract", "collect", "gather"}
                and output in parts
                and any(
                    _name(arg) == item
                    or isinstance(arg, ast.Attribute)
                    and _name(arg.value) == item
                    for arg in args
                )
            ):
                return member, output
    return None


def _replace(
    fn: ast.FunctionDef,
    helper: ast.FunctionDef,
    call: ast.Call,
    owner: frozenset[bytes],
    writes: Mapping[str, int],
    ordinary: Callable[[str], bool],
) -> Use | None:
    if (
        len(call.args) != 3
        or not (key := _literal(call.args[0]))
        or (
            call.keywords
            and (
                not helper.args.kwarg
                or not fn.args.kwarg
                or len(call.keywords) != 1
                or call.keywords[0].arg is not None
                or _name(call.keywords[0].value) != fn.args.kwarg.arg
                or writes.get(fn.args.kwarg.arg) != 1
            )
        )
    ):
        return None
    registry = _name(call.args[1])
    value = _name(call.args[2])
    if not _replacement(helper) or not registry or not value or writes.get(registry) != 1:
        return None
    steps = _body(fn)
    parameters = {arg.arg for arg in (*fn.args.args, *fn.args.kwonlyargs)}
    supplied = registry in parameters
    incoming = value in parameters
    if registry == value or value == "self":
        return None
    aliases: set[str] = set()
    receivers: set[ast.AST] = set()
    seen: set[tuple[str, str]] = set()
    origin: tuple[str, str] | None = None
    for i, stmt in enumerate(steps[:-1]):
        if _stops(stmt) or (
            isinstance(stmt, ast.If)
            and any(_name(n) in {value, registry} for n in ast.walk(stmt.test))
        ):
            return None
        target, source = _assigned(stmt)
        if target == registry and isinstance(source, ast.Attribute) and _name(source.value):
            origin = (_name(source.value), source.attr)
            if (
                origin in seen
                or (origin[0], "") in seen
                or origin[0] in aliases
                or origin[0] not in parameters
                or writes.get(origin[0]) != 1
            ):
                return None
            supplied = True
            continue
        if (
            supplied
            and incoming
            and target == value
            and source == call
            and (used := _consumer(steps[i + 1], value, writes, ordinary))
        ):
            return Use(
                "replace", frozenset({_digest(key)}), owner, _digest(used[1]), _digest(used[0])
            )
        if (
            not incoming
            and target == value
            and isinstance(source, ast.Call)
            and source != call
            and not any(_name(n) == value for n in ast.walk(source))
        ):
            incoming = True
        elif any(
            isinstance(n, ast.Name) and n.id == value and isinstance(n.ctx, ast.Store | ast.Del)
            for n in ast.walk(stmt)
        ):
            return None
        # A prior use can change the registry through a subscript, a call or an alias.
        for node in ast.walk(stmt):
            if _name(node) == registry:
                return None
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value:
                aliases.update(_aliases(node.value))
                if origin and origin[0] in aliases:
                    return None
            for changed in _instance_access(node, receivers):
                if origin and (changed == origin or changed == (origin[0], "")):
                    return None
                seen.add(changed)
            if isinstance(node, ast.Attribute):
                # The receiver may itself be a cast or another expression
                # that returns the owner without binding a local variable.
                for name in _aliases(node.value):
                    if (name, node.attr) == origin:
                        return None
                    seen.add((name, node.attr))

    return None


def candidate(fn: ast.FunctionDef, helper: ast.FunctionDef, link: Link) -> bool:
    """Discard unrelated calls before walking the caller or searching imports."""
    if link.caller.path == link.target.path or link.target.kind != "function":
        return False
    if file_stream_sizes.candidate(fn, helper):
        return True
    final = helper.body[-1]
    return isinstance(final, ast.Return) and (
        (fn.name == "__init__" and len(helper.args.args) == 1)
        or (
            len(helper.args.args) == 1
            and _name(helper.returns) == "int"
            and isinstance(final.value, ast.BinOp)
        )
        or (len(helper.args.args) == 3 and isinstance(final.value, ast.Name))
    )


def _owner_words(name: str) -> set[str]:
    # Keep the exact spelling a role in the question has to match.
    return {
        part.lower()
        for part in re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+", name)
        if len(part) >= 3
    }


def inspect_call(
    fn: ast.FunctionDef,
    cls: ast.ClassDef,
    helper: ast.FunctionDef,
    module: str,
    tree: ast.Module,
    writes: Mapping[str, int],
    redirected: frozenset[str],
    bindings: Mapping[str, int],
    caller: Frame | None,
    *,
    measures: Callable[[], bool],
    builtin_len: bool,
) -> Use | None:
    """Keep a compact use record only for a single verified import call."""
    if (
        cls.decorator_list
        or cls.keywords
        or helper.decorator_list
        or helper.args.posonlyargs
        or helper.args.vararg
        or helper.args.kwonlyargs
        or fn.args.posonlyargs
        or not fn.args.args
        or fn.args.args[0].arg != "self"
    ):
        return None
    if not caller or not (call := caller.calls.get((module, helper.name))):
        return None
    if bindings.get(module or helper.name) or bindings.get("self") != 1:
        return None
    names = _owner_words(cls.name)
    for base in cls.bases:
        names.update(_owner_words(_name(base.value if isinstance(base, ast.Subscript) else base)))
    owner = frozenset(map(_digest, names))

    if size := file_stream_sizes.measurement(
        fn, helper, call, writes, redirected, bindings, measures
    ):
        field, rendered = size
        return Use("measure", frozenset({_digest(field)}), owner, _digest(rendered))

    def ordinary(name: str) -> bool:
        return name not in redirected and _ordinary(tree, name, writes.get(name, 0))

    return (
        _forward(caller, bindings, helper, call, owner, ordinary, builtin_len=builtin_len)
        or _scale(fn, helper, call, owner)
        or _replace(fn, helper, call, owner, bindings, ordinary)
    )

"""Follow a measured length from a seekable stream into a size calculation."""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

from loom.file_intent import paired_locations
from loom.file_lookups import _assigned, _body
from loom.file_validators import _name

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from loom.file_intent import LocationPair


_INPUT = re.compile(
    r"(?:I|We) (?:send|upload|write|attach|pass|supply|read) (?:a|an|the) "
    r"(?:seekable )?(?:in-memory |binary )?stream"
    r"(?: as (?:a|an|the) (?:multipart |binary )?([a-z]+))?"
)
_MEASURE = re.compile(
    r"(?:[Ww]hich (?:helper|function) (?:measures|computes|gets) "
    r"(?:its|the stream's) (?:full |total )?(?:size|length) and restores "
    r"(?:the |its )?(?:cursor|position)|"
    r"[Ww]here is (?:the )?stream (?:size|length) (?:measured|computed) and "
    r"(?:the |its )?(?:cursor|position) restored)"
)
_ADD = re.compile(
    r"[Ww]here is (?:that|the|this) (?:byte count|length|size) (?:added|summed) "
    r"(?:to|with) (?:the )?rendered ([a-z]+) to (?:size|measure) (?:the )?([a-z]+) "
    r"(?:part|field|entry)"
)


def request(pair: LocationPair) -> tuple[str, str] | None:
    if not _MEASURE.fullmatch(pair.first) or not (add := _ADD.fullmatch(pair.second)):
        return None
    if pair.report:
        report = _INPUT.fullmatch(pair.report)
        if not report or report[1] and report[1] != add[2]:
            return None
    elif " its " in pair.first.partition(" and ")[0]:
        return None
    return add[2], add[1]


def requested(query: str) -> bool:
    """Both questions can fit the form while the report contradicts an operand."""
    pair = paired_locations(query)
    return pair is not None and bool(_MEASURE.fullmatch(pair.first) and _ADD.fullmatch(pair.second))


def _returned(helper: ast.FunctionDef) -> str:
    last = helper.body[-1]
    return _name(last.value) if isinstance(last, ast.Return) else ""


def candidate(fn: ast.FunctionDef, helper: ast.FunctionDef) -> bool:
    """Exclude unrelated calls before checking the two implementations."""
    return (
        len(helper.args.args) == 1
        and len(fn.args.args) == 1
        and not (fn.args.vararg or fn.args.kwarg or fn.args.kwonlyargs)
        and len(helper.body) >= 2
        and bool(_returned(helper))
        and isinstance(fn.body[-1], ast.Return)
        and isinstance(fn.body[-1].value, ast.BinOp)
        and isinstance(fn.body[-1].value.op, ast.Add)
    )


_ERRORS = {"OSError", "AttributeError", "Exception"}
_BUILTINS = {"len", "isinstance", "bytes", "str"}


def _safe_try(step: ast.Try) -> bool:
    if len(step.handlers) != 1:
        return False
    exc = step.handlers[0].type
    errors = exc.elts if isinstance(exc, ast.Tuple) else [exc]
    return (
        bool(errors)
        and all(_name(error) in _ERRORS for error in errors)
        and not step.orelse
        and not step.finalbody
        and not step.handlers[0].name
    )


def _measure(steps: list[ast.stmt], stream: str, size: str, os_module: bool) -> bool:
    """The seek must restore the saved offset on the same input."""
    match steps:
        case [ast.Try() as attempt] if _safe_try(attempt):
            match attempt.handlers[0].body:
                case [ast.Return(None)] | [ast.Return(ast.Constant(None))]:
                    steps = attempt.body
                case _:
                    return False
    if len(steps) != 3:
        return False
    offset, start = _assigned(steps[0])
    name, end = _assigned(steps[1])
    if not offset or name != size or len({offset, size, stream}) != 3:
        return False
    match start, end, steps[2]:
        case (
            ast.Call(ast.Attribute(ast.Name(a), "tell"), [], []),
            ast.Call(ast.Attribute(ast.Name(b), "seek"), [ast.Constant(0) as offset_arg, mode], []),
            ast.Expr(ast.Call(ast.Attribute(ast.Name(c), "seek"), [ast.Name(saved)], [])),
        ) if a == b == c == stream and saved == offset and type(offset_arg.value) is int:
            match mode:
                case ast.Constant(2) if type(mode.value) is int:
                    return True
                case ast.Attribute(ast.Name("os"), "SEEK_END"):
                    return os_module
    return False


def _descriptor(steps: list[ast.stmt], stream: str, size: str) -> bool:
    """The fast path must use the same input and produce the same unit."""
    if len(steps) != 2:
        return False
    fd, value = _assigned(steps[0])
    result, stat = _assigned(steps[1])
    match value, stat:
        case (
            ast.Call(ast.Attribute(ast.Name(arg), "fileno"), [], []),
            ast.Attribute(
                ast.Call(ast.Attribute(ast.Name("os"), "fstat"), [ast.Name(raw)], []), "st_size"
            ),
        ):
            return arg == stream and raw == fd and result == size and len({stream, size, fd}) == 3
    return False


def producer(
    fn: ast.FunctionDef,
    target: ast.Module,
    writes: Mapping[str, int],
    redirected: frozenset[str],
    local: Mapping[str, int],
    replaced: set[str],
) -> bool:
    """Check the measurement against the names visible in the helper."""
    steps = _body(fn)
    size = _returned(fn)
    if not replaced.isdisjoint(_BUILTINS):
        return False
    if isinstance(steps[0], ast.Try) and any(
        writes.get(name) or name in redirected or local.get(name) or name in replaced
        for name in _ERRORS
    ):
        return False
    os_module = (
        writes.get("os") == 1
        and not local.get("os")
        and "os" not in redirected
        and any(
            isinstance(n, ast.Import)
            and any(alias.name == "os" and alias.asname is None for alias in n.names)
            for n in target.body
        )
        and replaced.isdisjoint({"os", "SEEK_END", "fstat"})
    )
    stream = fn.args.args[0].arg
    if fn.args.kwarg or fn.args.defaults:
        return False
    before = steps[:-1]
    if _measure(before, stream, size, os_module):
        return True
    # A descriptor may not exist for an in-memory stream.
    return bool(
        os_module
        and len(before) == 1
        and isinstance((step := before[0]), ast.Try)
        and _safe_try(step)
        and _descriptor(step.body, stream, size)
        and _measure(step.handlers[0].body, stream, size, True)
    )


def _size_total(value: ast.expr | None, rendered: str, size: str) -> bool:
    match value:
        case ast.BinOp(left, ast.Add(), right):
            if _name(left) == size:
                left, right = right, left
            match left, right:
                case ast.Call(ast.Name("len"), [ast.Name(item)], []), ast.Name(count):
                    return item == rendered and count == size
    return False


def _other_type(step: ast.stmt, field: str) -> bool:
    """A text or byte string can have a separate length calculation."""
    match step:
        case ast.If(
            ast.Call(
                ast.Name("isinstance"),
                [ast.Attribute(ast.Name("self"), member), ast.Tuple(types)],
                [],
            ),
            [ast.Return()],
            [],
        ):
            return (
                member == field and bool(types) and all(_name(t) in {"str", "bytes"} for t in types)
            )
    return False


def _consumer(fn: ast.FunctionDef, call: ast.Call) -> tuple[str, str] | None:
    match call:
        case ast.Call(_, [ast.Attribute(ast.Name("self"), field)], []):
            pass
        case _:
            return None
    steps = _body(fn)
    if len(steps) < 3:
        return None
    rendered, data = _assigned(steps[0])
    match data:
        case ast.Call(ast.Attribute(ast.Name("self"), method), [], []) if method.startswith(
            "render_"
        ):
            obj = method.removeprefix("render_")
        case _:
            return None
    if not rendered or not obj.isalpha() or rendered == "self":
        return None
    if _other_type(steps[1], field):
        steps = steps[2:]
    else:
        steps = steps[1:]
    name, measured = _assigned(steps[0])
    if measured is not call or not name or name in ("self", rendered):
        return None
    match steps[1:]:
        case [ast.Return(value)]:
            pass
        case [
            ast.If(
                ast.Compare(ast.Name(test), [ast.Is()], [ast.Constant(None)]),
                [ast.Return(ast.Constant(None))],
                [],
            ),
            ast.Return(value),
        ] if test == name:
            pass
        case _:
            return None
    return (field, obj) if _size_total(value, rendered, name) else None


def measurement(
    fn: ast.FunctionDef,
    helper: ast.FunctionDef,
    call: ast.Call,
    writes: Mapping[str, int],
    redirected: frozenset[str],
    bindings: Mapping[str, int],
    measures: Callable[[], bool],
) -> tuple[str, str] | None:
    if not candidate(fn, helper):
        return None
    if any(writes.get(name) or name in redirected or bindings.get(name) for name in _BUILTINS):
        return None
    fields = _consumer(fn, call)
    if not fields:
        return None
    return fields if measures() else None

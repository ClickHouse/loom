"""Connect a typed operation on a Python factory result to its configuration."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

from server.code.app.search.factory_member import (
    _available,
    _joined,
    _one,
    _production,
    _rebound,
    decorator_call,
)
from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.app.search.ranked_python import plain_function, source_lines
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit

_FACTORY = re.compile(r"(?<![\w.])(\w+)\s*=(?!=)\s*((?:\w+\.)+)(\w+)\(\s*\)")
_ASSIGNMENT_END = re.compile(
    r"(?:[.!?:](?=\s|$)|[;`]|,?\s+(?:and\s+)?"
    r"(?:I|we|then|call|use|what|which|why|how|when|does|can|will|for|with|to|because)\b)",
    re.I,
)
_OPERATION = re.compile(r"(?<![\w.])((\w+)\.(\w+))\s*\(")


class Configuration(NamedTuple):
    method: int
    helper: int
    definition: CodeUnit
    signature: str
    parts: tuple[str, ...]


def import_context(query: str) -> str:
    """An explicit module import can look like the name of a file."""
    match = _FACTORY.search(query)
    if not match:
        return query
    module = re.escape(match[2][:-1])
    return re.sub(rf"\bimport {module}(?![\w/]|\.\S)", "import module", query)


def _types(nodes: list[ast.expr]) -> set[str]:
    # Match one complete union. Combining type arguments can invent coverage
    # when the registration describes two independent conversions.
    candidates = [n for n in nodes if isinstance(n, ast.BinOp | ast.Subscript)]
    if len(candidates) != 1:
        return set()
    arg = candidates[0]
    match arg:
        case ast.Subscript(
            value=ast.Name(id="Union") | ast.Attribute(value=ast.Name(id="typing"), attr="Union"),
            slice=ast.Tuple(elts=members),
        ):
            pending = members.copy()
        case ast.BinOp(op=ast.BitOr()):
            pending = [arg]
        case _:
            return set()
    names: set[str] = set()
    while pending:
        match pending.pop():
            case ast.Name(id=name):
                names.add(name)
            case ast.Constant(value=None):
                names.add("None")
            case ast.BinOp(left=left, op=ast.BitOr(), right=right):
                pending.extend((left, right))
            case _:
                return set()
    return names


def _request(text: str, factory: CodeUnit) -> tuple[str, set[str]] | None:
    match = _FACTORY.search(text)
    if (
        not match
        or not _ASSIGNMENT_END.match(text, match.end())
        or match[3] != bare_name(factory.symbol)
        or not ("." + factory.symbol.partition("::")[0] + ".").endswith("." + match[2])
        or len(re.findall(r"(?<![=!<>])=(?!=)", text)) != 1
    ):
        return None
    receiver = match[1]
    calls = list(_OPERATION.finditer(text, match.end()))
    if (
        not 1 <= len(calls) <= 4
        or len(calls) + 1 != text.count("(")
        or any(m[2] != receiver or m[3] != calls[0][3] for m in calls)
        or len(re.findall(rf"\b{receiver}\b", text)) != len(calls) + 1
    ):
        return None
    names: set[str] = set()
    for call in calls:
        parsed = decorator_call(text, call)
        if not parsed or not (types := _types(parsed[0].args)) or (names and names != types):
            return None
        names = types
    return (calls[0][3], names) if len(names) >= 2 else None


def _constructs(factory: CodeUnit, setup: str, method: str) -> str:
    fn = python_function("".join(source_lines(factory)))
    if (
        not isinstance(fn, ast.FunctionDef)
        or fn.name != bare_name(factory.symbol)
        or fn.col_offset
        or len(fn.args.args) + len(fn.args.posonlyargs) > len(fn.args.defaults)
        or None in fn.args.kw_defaults
    ):
        return ""
    # Follow the same local through construction, an explicit setup and return.
    match fn.body[-3:]:
        case [
            ast.Assign(targets=[ast.Name(id=value)], value=ast.Call(func=ast.Name(id=owner))),
            ast.Expr(
                value=ast.Call(func=ast.Name(id=called), args=[ast.Name(id=arg)], keywords=[])
            ),
            ast.Return(value=ast.Name(id=result)),
        ] if called == setup and value == arg == result:
            pass
        case _:
            return ""
    nodes = list(ast.walk(fn))
    counts = binding_counts(nodes)
    if fn.decorator_list:
        match fn.decorator_list:
            case [ast.Call(func=ast.Name(), args=[ast.Name(id=decorated)], keywords=[])] if (
                decorated == owner
            ):
                pass
            case _:
                return ""
    if (
        counts[value] != 1
        or counts[owner]
        or counts[setup]
        or any(namespace_access(n) or isinstance(n, ast.Yield | ast.YieldFrom) for n in nodes)
        or (isinstance(fn.returns, ast.Name) and fn.returns.id != owner)
        or sum(isinstance(n, ast.Return) for n in nodes) != 1
        or writes_attribute(nodes, {method})
    ):
        return ""
    return owner


def _strategy(unit: CodeUnit, types: set[str], method: str) -> str:
    fn = plain_function(unit, [])
    if (
        not fn
        or len(params := fn.args.posonlyargs + fn.args.args) != 1
        or None in fn.args.kw_defaults
    ):
        return ""
    receiver = params[0].arg
    counts = binding_counts(ast.walk(fn))
    if (
        counts[receiver] != 1
        or any(counts[t] for t in types)
        or writes_attribute(ast.walk(fn), {method})
        or any(
            isinstance(n, ast.Yield | ast.YieldFrom | ast.Return) or namespace_access(n)
            for n in ast.walk(fn)
        )
    ):
        return ""
    names = []
    for stmt in fn.body:
        if (
            isinstance(stmt, ast.Expr)
            and isinstance(call := stmt.value, ast.Call)
            and isinstance(call.func, ast.Name)
            and not counts[call.func.id]
            and any(isinstance(a, ast.Name) and a.id == receiver for a in call.args)
            and types <= _types(call.args)
        ):
            names.append(call.func.id)
    return names[0] if len(names) == 1 else ""


def registration_source(unit: CodeUnit, parts: list[CodeUnit]) -> tuple[CodeUnit, str] | None:
    """Keep the declaration on a continuation whose body omits parameter defaults."""
    if (
        any(p.path != unit.path or p.symbol != unit.symbol for p in parts)
        or not (definition := _joined(unit, parts))
        or not (fn := plain_function(unit, parts))
    ):
        return None
    if definition.start_line == unit.start_line or unit.signature:
        return definition, ""
    lines = definition.body.split("\n")
    header = "\n".join(lines[: fn.body[0].lineno - 1]).rstrip()
    if not 0 < len(header) <= 512 or not header.endswith(":"):
        return None
    return definition, header


def configuration(
    st: _SearchState, ranked: list[CodeUnit], query: str, hidden: list[CodeUnit]
) -> Configuration | None:
    """A parameter-specific registration can be stronger than another factory."""
    setup, factory = ranked[:2]
    if (
        len(st.definition_rows) != 1
        or str(st.definition_rows[0]["chunk_id"]) != factory.unit_id
        or setup.path != factory.path
        or any(
            not _production(u) or u.via != "both" or u.symbol.count("::") != 1
            for u in (setup, factory)
        )
        or any(
            u.namespace or unnumbered(u.symbol) in {setup.symbol, factory.symbol} for u in hidden
        )
        or not (request := _request(query, factory))
    ):
        return None
    method, types = request
    owner = _constructs(factory, bare_name(setup.symbol), method)
    if not owner or not (name := _strategy(setup, types, method)):
        return None
    member = _one(ranked, factory.path.rpartition("/")[0], f"{owner}::{method}")
    matches = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if bare_name(unnumbered(u.symbol)) == name and u.symbol.count("::") == 1 and _production(u)
    ]
    if (
        member is None
        or ranked[member].path != factory.path
        or ranked[member].via != "both"
        or any(unnumbered(u.symbol) == ranked[member].symbol for u in hidden)
        or not (operation := plain_function(ranked[member], []))
        or not (params := operation.args.posonlyargs + operation.args.args)
        or params[0].arg != "self"
        or not _available(ranked[member], operation, [*ranked, *hidden], check_module=True)
        or len(matches) != 1
        or (helper := matches[0]) < _FIRST_PAGE
    ):
        return None
    hit = ranked[helper]
    parts = [u for u in hidden if u.path == hit.path and u.symbol == hit.symbol]
    if not (source := registration_source(hit, parts)):
        return None
    definition, signature = source
    if any(_rebound(u, [*ranked, *hidden]) for u in (setup, factory, definition)):
        return None
    return Configuration(member, helper, definition, signature, tuple(u.unit_id for u in parts))

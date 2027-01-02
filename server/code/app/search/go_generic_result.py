"""Follow the type argument a Go package wrapper passes to a result producer."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from server.code.app.search.go_callbacks import (
    _body,
    _field,
    _Function,
    _one,
    _parse,
    _parts,
    _returned,
    _text,
    callback_lookup,
)
from server.code.app.search.go_evidence import _QUOTED, _subject, go_source, package_selector
from server.code.app.search.go_method_path import _members
from server.code.app.search.go_result import _package_bound
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP
from server.code.domain.anchor import unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.edges_treesitter import (
    _go_generic_conversion,
    _go_generic_conversion_name,
)
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.units import CodeUnit


def _parameter(node: Any, field: str) -> str:
    param = _one(node, field)
    if not param or len(param.children_by_field_name("name")) != 1:
        return ""
    name = _text(param, "name")
    return name if name != "_" else ""


def _returned_name(step: Any) -> str:
    if step.type != "return_statement":
        return ""
    values = _parts(_one(step))
    return _text(values[0]) if values and values[0].type == "identifier" else ""


def _writes_binding(block: Any, name: str) -> bool:
    for node in named_descendants(block):
        if node.type in {"short_var_declaration", "assignment_statement", "range_clause"}:
            if any(_text(n).strip("() ") == name for n in _parts(node, "left")):
                return True
        elif node.type in {"inc_statement", "dec_statement", "unary_expression"}:
            if _text(_one(node)).strip("() ") == name:
                return True
        elif node.type == "var_spec" and any(
            _text(n) == name for n in node.children_by_field_name("name")
        ):
            return True
    return False


def _reaches_result(call: Any) -> bool:
    step = call.parent.parent
    if _returned(step) == call:
        return True
    if step.type != "short_var_declaration" or _one(step, "right") != call:
        return False
    names = _parts(step, "left")
    if not names or (name := _text(names[0])) == "_" or step.parent.type != "statement_list":
        return False
    after = [s for s in _parts(step.parent) if s.start_byte > step.end_byte]
    if not after or any(s.type != "if_statement" or _writes_binding(s, name) for s in after[:-1]):
        return False
    last = after[-1]
    if _returned_name(last) == name:
        return True
    # A loop can put each converted value into the returned slice.
    left = _one(last, "left")
    if (
        last.type != "assignment_statement"
        or _text(_one(last, "right")) != name
        or not left
        or left.type != "index_expression"
    ):
        return False
    loop = step.parent.parent.parent
    if not loop or loop.type != "for_statement" or loop.parent.type != "statement_list":
        return False
    target = _text(left, "operand")
    following = [s for s in _parts(loop.parent) if s.start_byte > loop.end_byte]
    return bool(
        target
        and following
        and _returned_name(following[0]) == target
        and not _writes_binding(loop, target)
    )


def _next(fn: _Function, parameter: str, typ: str) -> str | None:
    """An empty name ends the path. An ambiguous step invalidates it."""
    body = _field(fn.node, "body")
    nodes = list(named_descendants(body))
    calls = [n for n in nodes if _go_generic_conversion(n)]
    if not calls:
        return ""
    if len(calls) != 1 or any(n.type == "func_literal" for n in nodes):
        return None
    # The Go grammar reads F[T](x) as a conversion. As in the indexer,
    # require the target to resolve to a function before treating it as a call.
    call = calls[0]
    alias, name = _go_generic_conversion_name(call, fn.source)
    arg = _text(_one(_field(call, "type"), "type_arguments"))
    if (
        alias
        or not name
        or not arg.isidentifier()
        or (typ and arg != typ)
        or name in (parameter, typ)
        or sum(n.type in {"identifier", "type_identifier"} and _text(n) == name for n in nodes) != 1
    ):
        return None
    if not typ:
        steps = _body(fn.node)
        if len(steps) != 1 or _returned(steps[0]) != call or _text(call, "operand") != parameter:
            return None
    elif not _reaches_result(call):
        return None
    return name


def _chain(
    ranked: list[CodeUnit], hidden: Sequence[CodeUnit], deadline: Budget | None
) -> tuple[int, ...]:
    entry = ranked[0]
    if sum(unnumbered(u.symbol) == entry.symbol for u in (*ranked, *hidden)) != 1:
        return ()
    members = _members(entry, ranked, hidden)
    package = entry.symbol.partition("::")[0]
    indices = {u.symbol: i for i, u in enumerate(ranked[:_POOL_KEEP])}
    chain: list[int] = []
    i = 0
    while i not in chain and len(chain) < _FIRST_PAGE - 1:
        unit = ranked[i]
        if unit.via != "both" or not (fn := _parse(unit, i, deadline)):
            return ()
        typ = _parameter(fn.node, "type_parameters")
        if (
            (i == 0 and _field(fn.node, "type_parameters"))
            or (i != 0 and not typ)
            or not (parameter := _parameter(fn.node, "parameters"))
            or not _field(fn.node, "result")
        ):
            return ()
        chain.append(i)
        name = _next(fn, parameter, typ)
        if name == "":
            return tuple(chain) if len(chain) > 1 else ()
        if not name:
            return ()
        symbol = f"{package}::{name}"
        if symbol not in members or symbol not in indices:
            return ()
        i = indices[symbol]
    return ()


def _one_argument(text: str, start: int) -> bool:
    """A comma inside a collection literal does not separate arguments."""
    closing = {"(": ")", "[": "]", "{": "}"}
    expected = [")"]
    for i in range(start, len(text)):
        token = text[i]
        if token in closing:
            expected.append(closing[token])
        elif token in ")]}":
            if token != expected.pop():
                return False
            if not expected:
                return bool(text[start:i].strip())
        elif token in ",;" and len(expected) == 1:
            # Go permits a trailing comma, including before a newline.
            return (
                token == ","
                and bool(text[start:i].strip())
                and text[i + 1 :].lstrip().startswith(")")
            )
    return False


async def generic_result(
    ranked: list[CodeUnit], query: str, hidden: Sequence[CodeUnit], deadline: Budget | None
) -> tuple[int, ...]:
    from server.code.app.search.function_question import asks_for_behavior_source

    entry = ranked[0]
    if (
        "[" not in entry.body
        or len(query) > MAX_BODY_CHARS
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or not go_source(entry.path, resolved_wrapper=True)
        or not (subject := _subject(query))
        or package_selector(entry) != subject
        or not asks_for_behavior_source(query)
    ):
        return ()
    text = _QUOTED.sub("_", query).replace("`", "")
    package, name = subject
    if (
        any(mark in text for mark in ('"', "//", "/*"))
        or _package_bound(text, package)
        or re.search(rf"\bimport\s+(?:\(|_|{re.escape(package)}\b)", text)
        or any(
            not _one_argument(text, call.end())
            for call in re.finditer(rf"(?<![\w.]){re.escape(package + '.' + name)}\s*\(", text)
        )
    ):
        return ()
    return await callback_lookup(lambda: _chain(ranked, hidden, deadline), deadline)

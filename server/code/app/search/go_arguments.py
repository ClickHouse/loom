"""Find the Go callback arguments selected by a literal input."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from itertools import combinations
from typing import Any

from server.code.app.search.go_callbacks import (
    _binding,
    _body,
    _field,
    _Function,
    _one,
    _parse,
    _parts,
    _Resolve,
    _returned,
    _text,
    callback_lookup,
)
from server.code.app.search.go_delegation import _source, helper_index
from server.code.app.search.go_evidence import _INERT, _QUOTED, _declaration, package_selector
from server.code.app.search.go_method_path import _members, receiver_body
from server.code.app.search.go_observations import _SELECTOR
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP
from server.code.domain.anchor import bare_name
from server.code.domain.deadline import Budget
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.units import CodeUnit

_INPUT = re.compile(r'(?<![\w.])(\w+)\.([A-Z]\w*)\(\[\]string\{"([^"\\\s]+)"\}\)')


def _params(node: Any) -> list[tuple[str, str]]:
    return [
        (_text(name), _text(param, "type"))
        for param in _parts(node, "parameters")
        for name in param.children_by_field_name("name")
    ]


def _call(step: Any) -> Any:
    if step.type == "expression_statement":
        return _one(step)
    return _returned(step) or _one(step, "right")


def _forward(entry: _Function) -> tuple[str, str, int, list[str]] | None:
    """A local function passes its own parameters straight to the receiver."""
    params = _params(entry.node)
    if len(params) != 1 or params[0][1] != "[]string":
        return None
    seq = params[0][0]
    steps = _body(entry.node)
    bindings = [(i, *_binding(s)) for i, s in enumerate(steps[:-1])]
    closures = [(i, name, fn) for i, name, fn in bindings if fn and fn.type == "func_literal"]
    if len(closures) != 1:
        return None
    i, local, fn = closures[0]
    # A previous call or assignment can change the item before dispatch.
    prefix = entry.source[: steps[i].start_byte].decode().partition("{")[2]
    if re.search(rf"\b{seq}\b", re.sub(rf"(?<![\w.])len\({seq}\)", "", prefix)):
        return None
    passed = _call(steps[i + 1])
    route = entry.method(passed, {entry.receiver}, with_args=True)
    if (
        not route
        or local in {"", "_", seq, entry.receiver}
        or [_text(a) for a in _parts(passed, "arguments")] != [seq, local]
        or len(body := _body(fn)) != 1
    ):
        return None
    out = _call(body[0])
    sink = entry.method(out, {entry.receiver}, with_args=True)
    bound = _params(fn)
    types = dict(bound)
    args = [_text(a) for a in _parts(out, "arguments")]
    if not sink or not args or entry.receiver in types or not set(args) <= types.keys() - {"_"}:
        return None
    return route, sink, len(bound), [types[name] for name in args]


def _matches(test: str, item: str, value: str) -> bool | None:
    """Only simple byte comparisons and length checks with known operands."""
    for term in test.split(" || "):
        if m := re.fullmatch(rf"len\({item}\) (==|!=) (0|[1-9][0-9]{{0,3}})", term):
            equal, op = len(value) == int(m[2]), m[1]
        elif m := re.fullmatch(rf"{item}\[(0|[1-9][0-9]{{0,3}})\] (==|!=) '(.)'", term):
            if int(m[1]) >= len(value):
                return None
            equal, op = value[int(m[1])] == m[3], m[2]
        else:
            return None
        if equal == (op == "=="):
            return True
    return False


def _dispatch(route: _Function, value: str) -> tuple[str, list[str]] | None:
    """Follow the first iteration until it passes the item and the callback on."""
    params = _params(route.node)
    body = _body(route.node)
    if (
        len(params) != 2
        or params[0][1] != "[]string"
        or not body
        or body[0].type != "for_statement"
    ):
        return None
    (seq, typ), (callback, action) = params
    loop = body[0]
    clause = _text(_parts(loop)[0])
    steps = _body(loop)
    if clause == f"len({seq}) > 0" and len(steps) >= 2:
        item, initial = _binding(steps.pop(0))
        if not item or _text(initial) != f"{seq}[0]" or _text(steps.pop(0)) != f"{seq} = {seq}[1:]":
            return None
    elif m := re.fullmatch(rf"_, (\w+) := range {seq}", clause):
        item = m[1]
    else:
        return None
    if not item.isidentifier() or len({seq, item, callback, route.receiver, "_"}) != 5:
        return None
    while steps:
        step = steps.pop(0)
        if step.type != "if_statement":
            call = _call(step)
            name = route.method(call, {route.receiver}, with_args=True)
            args = [_text(a) for a in _parts(call, "arguments")]
            if name and args in ([item, callback], [item, seq, callback]):
                return name, ["string", *([typ] if len(args) == 3 else []), action]
            return None
        match = _matches(_text(step, "condition"), item, value)
        if match is None or _field(step, "initializer"):
            return None
        chosen = "consequence" if match else "alternative"
        if _field(step, chosen):
            steps = _body(step, chosen)
    return None


def _path(
    ranked: list[CodeUnit],
    methods: dict[str, int],
    entry: str,
    value: str,
    deadline: Budget | None,
    *,
    membership: str | None,
) -> tuple[int, ...]:
    def resolve(name: str) -> _Function | None:
        i = methods.get(name)
        if i is None or not (decl := _declaration(ranked[i])) or not receiver_body(decl):
            return None
        return _parse(ranked[i], i, deadline)

    if not (start := resolve(entry)) or not (edge := _forward(start)):
        return ()
    router, output, arity, types = edge
    if (
        methods.get(output, _FIRST_PAGE) >= _FIRST_PAGE - 1
        or not (sink := resolve(output))
        or [typ for _, typ in _params(sink.node)] != types
    ):
        return ()
    if not (route := resolve(router)) or not (dispatch := _dispatch(route, value)):
        return ()
    name, expected = dispatch
    if not (producer := resolve(name)) or producer.position < _FIRST_PAGE:
        return ()
    params = _params(producer.node)
    if [typ for _, typ in params] != expected:
        return ()
    # One use of the callback parameter rules out rebinding and other calls.
    callback = params[-1][0]
    code = _declaration(ranked[producer.position])
    if not code or len(re.findall(rf"\b{callback}\b", code[1].partition("{")[2])) != 1:
        return ()
    if not any(
        _text(call := _call(s), "function") == callback and len(_parts(call, "arguments")) == arity
        for s in _body(producer.node)
    ):
        return ()
    path = start.position, sink.position, route.position, producer.position
    if membership is None:
        return path
    if 0 in path or (helper := _covered_reader(ranked, sink.position, resolve, membership)) is None:
        return ()
    return helper, *path


def _words(node: Any) -> list[str]:
    return re.findall(r"\b\w+\b", _INERT.sub(" ", _text(node)))


def _returns_all(body: list[Any], tail: list[Any], inputs: set[str]) -> bool:
    """Follow the visitor's accumulator through the return or a complete output loop."""
    target, value = _binding(body[-1], "assignment_statement")
    if not target.isidentifier() or not tail or not (result := _returned(tail[-1])):
        return False
    if any(target in _words(s) for s in body[:-1]):
        return False
    if _text(body[-1], "operator") == "+=":
        return len(tail) == 1 and _text(result) == target
    added = _parts(value, "arguments")
    if (
        _text(value, "function") != "append"
        or len(added) != 2
        or _text(added[0]) != target
        or added[1].type not in {"identifier", "selector_expression"}
    ):
        return False
    if len(tail) == 1:
        args = _parts(result, "arguments")
        return (
            _text(result, "function") == "strings.Join"
            and len(args) == 2
            and _text(args[0]) == target
            and args[1].type in {"interpreted_string_literal", "raw_string_literal"}
        )
    return len(tail) == 2 and _prints_rows(tail[0], result, target, inputs)


def _prints_rows(statement: Any, result: Any, target: str, inputs: set[str]) -> bool:
    """The writer must emit every row or its identifying prefix directly."""
    if statement.type != "for_statement" or not (steps := _body(statement)):
        return False
    clause = _parts(statement)[0]
    loop = re.fullmatch(rf"_, (\w+) := range {target}", _text(clause))
    write = _call(steps.pop())
    args = _parts(write, "arguments")
    if (
        not loop
        or _text(write, "function") not in {"fmt.Fprint", "fmt.Fprintln"}
        or len(args) < 2
        or not (dest := _text(args[0])).isidentifier()
        or _text(result) != f"{dest}.String()"
    ):
        return False
    row = loop[1]
    protected = {dest, target}
    visible = {row}
    for step in steps:
        key, expr = _binding(step)
        if (
            not key.isidentifier()
            or key == row
            or not (inputs | protected).isdisjoint(_words(step))
        ):
            return False
        parts = _parts(expr, "arguments")
        if (
            _text(expr, "function") in {"strings.Index", "strings.IndexByte"}
            and len(parts) == 2
            and _text(parts[0]) == row
        ):
            visible.add(f"{row}[:{key}]")
    # A width can be passed to a formatter for the rest of the same row.
    # Never let it slice the collection or change the destination.
    for extra in args[2:]:
        words = _words(extra)
        if not protected.isdisjoint(words):
            return False
        if not inputs.isdisjoint(words) and (
            not _text(extra, "function").isidentifier()
            or row not in words
            or any(
                _text(a) not in inputs and not inputs.isdisjoint(_words(a))
                for a in _parts(extra, "arguments")
            )
        ):
            return False
    return _text(args[1]) in visible


def _skip_field(reader: _Function) -> str:
    """The reader must visit unconditionally and skip the item before emitting anything."""
    inputs = {name for name, _ in _params(reader.node)}
    steps = _body(reader.node)
    for index, step in enumerate(steps):
        # A wrapper argument can select a second filter. It may be used for
        # formatting once the visitor has finished collecting the items.
        words = _words(step)
        if not inputs.isdisjoint(words):
            return ""
        if step.type in {"var_declaration", "short_var_declaration"}:
            continue
        call = _one(step)
        fn = _one(call, "arguments")
        if (
            step.type != "expression_statement"
            or words.count("return") != 1
            or not reader.method(call, {reader.receiver}, with_args=True)
            or not fn
            or fn.type != "func_literal"
            or len(params := _params(fn)) != 1
            or not (body := _body(fn))
            or not _returns_all(body, steps[index + 1 :], inputs)
        ):
            return ""
        match = re.fullmatch(rf"if {params[0][0]}\.(\w+) \{{\s*return\s*}}", _text(body[0]))
        return match[1] if match else ""
    return ""


def _covered_reader(
    ranked: list[CodeUnit], sink: int, resolve: _Resolve, membership: str
) -> int | None:
    """A named reader may yield its slot if the setup documents and sets its exclusion."""
    root, last = ranked[0], ranked[_FIRST_PAGE - 1]
    helper = helper_index([u.symbol for u in ranked], last.symbol, _source(last))
    if (
        helper is None
        or not (reader := resolve(bare_name(ranked[helper].symbol)))
        or reader.position != helper
        or not (field := _skip_field(reader))
        or (membership and membership.casefold() != field.casefold())
        or not (setup := resolve(bare_name(root.symbol)))
        or not (output := _declaration(ranked[sink]))
    ):
        return None
    # A forwarding method can answer a second question. Its subject must
    # already be mentioned in the setup documentation, even for a plural.
    doc = root.body.removesuffix("\n").split("\n")[: -(root.end_line - root.start_line + 1)]
    terms = code_tokens(bare_name(last.symbol))
    if not terms or terms[-1].removesuffix("s") not in {
        t.removesuffix("s") for t in code_tokens(" ".join(doc))
    }:
        return None
    checked = set(re.findall(r"\bif \w+\.(\w+) (?:!=|==)", output[1])) - {field}
    # A conditional write or a later reset cannot establish the exclusion.
    bindings = [_binding(s, "assignment_statement") for s in _body(setup.node)]
    writes = Counter(re.findall(r"\b(\w+\.\w+)\s*=(?!=)", _text(setup.node, "body")))
    direct = {name: _text(value) for name, value in bindings if writes[name] == 1}
    for name, value in direct.items():
        obj, _, member = name.partition(".")
        if member == field and value == "true" and any(f"{obj}.{k}" in direct for k in checked):
            return helper
    return None


async def select_go_arguments(
    ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit], deadline: Budget | None
) -> tuple[tuple[int, ...], str] | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    first = ranked[0]
    if (
        len(ranked) <= _FIRST_PAGE
        or len(query) > MAX_BODY_CHARS
        or not query.endswith("?")
        or any(u.namespace for u in duplicates)
        or len(calls := _INPUT.findall(query)) != 1
        or not asks_for_behavior_source(query)
    ):
        return None
    obj, entry, literal = calls[0]
    package, member = package_selector(first)
    typ, _, root = member.partition("::")
    prose = _QUOTED.sub(" ", query)
    if (
        not root.isidentifier()
        or obj == package
        or not literal.isascii()
        or re.search(rf"\b{obj}\s*:?=(?!=)", prose)
        or not re.search(rf"(?<![\w.]){obj}\.{root}\(", prose)
        or len(re.findall(rf"(?<![\w.]){obj}\.{entry}\(", prose)) != 1
        or f"{obj}.{entry}([]string{{ }})" not in prose
        or {(o, n) for o, n in _SELECTOR.findall(prose) if o != obj} != {(package, typ)}
        or any(o != obj for o in re.findall(r"(?<![\w.])(\w+)\.\w+\(", prose))
    ):
        return None
    owner = first.symbol.rpartition("::")[0]
    units = _members(first, ranked, duplicates)
    methods = {
        bare_name(u.symbol): i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if u.path == first.path and u.symbol in units and u.symbol.rpartition("::")[0] == owner
    }
    if root not in methods or entry not in methods:
        return None
    last = bare_name(ranked[_FIRST_PAGE - 1].symbol)
    reader = rf"\b{obj}\.{re.escape(last)}\(\)"
    cover = methods.get(last) == _FIRST_PAGE - 1 and bool(re.search(reader, prose))
    membership = None
    if cover:
        # Setup can cover membership after the update, never the arguments
        # chosen by the wrapper or the state preceding the update.
        requests = re.split(r"(?<=[.?!])\s+", query)
        question = re.fullmatch(
            rf"(?:(?:which|what) \w+ (?:appear|show up|are listed) in {reader}|"
            rf"(?:will|does) {reader} (?:include|show|contain|list) (?:the )?(?P<field>\w+) \w+)\?",
            requests[-1],
            re.I,
        )
        if (
            not question
            or prose.count(f"{obj}.{root}(") != 1
            or prose.index(f"{obj}.{root}(") > prose.index(f"{obj}.{entry}(")
            or re.search(r"\b(?:before|without|unless|instead|prior|not)\b", prose, re.I)
            or len(re.findall(reader, prose)) != 1
            or not any(
                part.endswith("?") and asks_for_behavior_source(part) for part in requests[:-1]
            )
            or sum(bare_name(u.symbol) == last for u in ranked[:_POOL_KEEP]) != 1
        ):
            return None
        # A general listing asks about all items. A narrower request must
        # identify the precise property tested by the exclusion guard.
        membership = question["field"] or ""
    path = await callback_lookup(
        lambda: _path(ranked, methods, entry, literal, deadline, membership=membership), deadline
    )
    if not path or len(set(path)) != len(path):
        return None
    used = {0, *path}
    if cover:
        # The reader's helper verifies the observation but needs no new slot.
        used.add(_FIRST_PAGE - 1)
        path = path[1:]
    selected = tuple(i for i in range(_FIRST_PAGE - 1) if i == 0 or i in path) + (path[-1],)
    if not group_subject(
        query,
        [*ranked[: _FIRST_PAGE - 1], ranked[selected[-1]]],
        tuple(ranked[i].unit_id for i in selected),
    ):
        return None
    if cover:
        query = re.sub(reader, "it", query)
    if any(
        ranked[a].start_line <= ranked[b].end_line and ranked[b].start_line <= ranked[a].end_line
        for a, b in combinations(used, 2)
    ):
        return None
    return selected, query

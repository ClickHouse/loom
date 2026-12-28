"""Locate the deferred recovery that lets a Go loop call the next callback."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from loom.file_intent import location_request, simple_report
from loom.file_options import (
    _body,
    _child,
    _imports,
    _items,
    _nodes,
    _parser,
    _rebound,
    _text,
    go_loader,
    go_variants,
)
from loom.file_selection import _ordered_anchors, _separate_request

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_links import Link
    from loom.file_options import _Decl

_CALLBACK = r"(?:callback|handler|hook|listener)s?"
_REPORT = r"(?:report|log|print)"
_PANIC = rf"(?:(?:a|the|that|each) )?(?:[a-z]+ {_CALLBACK} )?panics?(?: from [a-z]+ {_CALLBACK})?"
_ACTION = re.compile(
    r"where does (?:the )?([a-z]+) (?:catch|recover(?: from)?) "
    rf"(?:and {_REPORT} {_PANIC}|{_PANIC} and {_REPORT} (?:it|them))"
    r"(?: before (?:continuing|moving on))?"
)


def needs_recovery(query: str, catalog: FileCatalog) -> bool:
    """A receiver's filename cannot show whether each callback is protected."""
    return bool(
        len(query) <= 256
        and "panic" in query.lower()
        and re.search(rf"\b{_CALLBACK}\b", query, re.I)
        and re.search(r"\b(?:catch|recover)\b", query, re.I)
        and any(m.path.endswith(".go") for m in catalog._modules)
    )


def _calls(catalog: FileCatalog) -> list[Link]:
    if (
        not 1 <= len(catalog._links) <= 256
        or len(catalog._modules) > 32
        or sum(m.size_bytes or 0 for m in catalog._modules) > 128 * 1024
    ):
        return []
    return [
        link
        for link in catalog._links
        if link.kind == "calls"
        and link.caller.kind == link.target.kind == "function"
        and link.caller.path.endswith(".go")
        and link.target.path.endswith(".go")
        and link.caller.path.rpartition("/")[0] == link.target.path.rpartition("/")[0]
        and link.target.qualified
        == link.caller.qualified.partition("::")[0] + "::" + link.target.name
        and link.caller.qualified.count("::") == 2
    ]


def recovery_call(query: str, catalog: FileCatalog, *, cold: bool = False) -> Link | None:
    """Bind the callback phase to one indexed method on the requested receiver."""
    ask = location_request(query)
    if (
        not ask
        or _ordered_anchors(query)
        or _separate_request(query)
        or not (match := _ACTION.fullmatch(ask.action.lower()))
        or (ask.report and (not simple_report(ask.report) or "panic" not in ask.report.lower()))
        or re.search(r"\b(?:not|never|without|no|except|or|stopped|halted)\b", query, re.I)
    ):
        return None
    phases = set(re.findall(rf"\b([a-z]+) {_CALLBACK}\b", query.lower()))
    if len(phases) != 1:
        return None
    if phases == {"shutdown"}:
        phases.add("exit")
    owners = [
        row
        for name, rows in catalog._owners.items()
        if name.lower() == match[1]
        for row in rows
        if row.kind == "struct" and row.path.endswith(".go")
    ]
    if len(owners) != 1:
        return None
    methods = [
        row
        for name, rows in catalog._owners.items()
        if name.lower() in phases
        for row in rows
        if row.qualified == owners[0].qualified + "::" + name
    ]
    if len(methods) != 1:
        return None
    calls = [link for link in _calls(catalog) if link.caller is methods[0]]
    return calls[0] if len(calls) == 1 and (not cold or _parser() is not None) else None


def _reports(branch: Node, imports: set[str], callback: str) -> bool:
    init = branch.child_by_field_name("initializer")
    if (
        branch.type != "if_statement"
        or branch.child_by_field_name("alternative")
        or not init
        or init.type != "short_var_declaration"
        or _child(init, "right") != "recover()"
        or not (value := _child(init, "left")).isidentifier()
        or value in ("_", "nil", "fmt", "os", "log")
        or not (condition := branch.child_by_field_name("condition"))
        or _child(condition, "operator") != "!="
        or {_child(condition, "left"), _child(condition, "right")} != {value, "nil"}
        or len(steps := _body(branch, "consequence")) != 1
        or steps[0].type != "expression_statement"
    ):
        return False
    call = _items(steps[0])[0]
    args = _items(call.child_by_field_name("arguments"))
    sink = _child(call, "function")
    if sink in ("fmt.Fprint", "fmt.Fprintln"):
        if '"os"' not in imports or not args or _text(args.pop(0)) != "os.Stderr":
            return False
    elif sink not in ("fmt.Print", "fmt.Println", "log.Print", "log.Println"):
        return False
    package = sink.partition(".")[0]
    # Nested calls could panic again before the write or discard the recovered value.
    return (
        callback not in (package, "os")
        and f'"{package}"' in imports
        and any(_text(arg) == value for arg in args)
        and all(_text(arg) == value or arg.type.endswith("_string_literal") for arg in args)
    )


def _protected(fn: Node) -> bool:
    steps = _body(fn)
    if (
        not (param := re.fullmatch(r"\((\w+) func\(\)\)", _child(fn, "parameters")))
        or param[1] in ("_", "nil", "recover")
        or fn.child_by_field_name("result")
        or len(steps) != 2
        or steps[0].type != "defer_statement"
        or _text(steps[1]) != param[1] + "()"
    ):
        return False
    call = _items(steps[0])[0]
    closure = call.child_by_field_name("function")
    return bool(
        closure
        and closure.type == "func_literal"
        and not closure.child_by_field_name("result")
        and _child(closure, "parameters") == _child(call, "arguments") == "()"
        and len(guard := _body(closure)) == 1
        and _reports(guard[0], _imports(fn.parent), param[1])
    )


def _dispatch(loop: Node) -> str:
    if (
        loop.type != "for_statement"
        or len(steps := _body(loop)) != 1
        or not (clause := re.fullmatch(r"_,\s*(\w+)\s*:=\s*range\s+(\w+)", _text(_items(loop)[0])))
        or not (call := re.fullmatch(rf"(\w+)\({clause[1]}\)", _text(steps[0])))
        or len({"_", *clause.groups(), call[1]}) != 4
    ):
        return ""
    return call[1]


def _verified(link: Link, decls: Mapping[str, _Decl]) -> bool:
    method = link.caller.qualified.partition("::")[2]
    owner = method.partition("::")[0]
    name = link.target.name
    caller, target = decls.get(method), decls.get(name)
    if (
        not (receiver := decls.get(owner))
        or receiver.row.kind != "struct"
        or receiver.row.qualified != link.caller.qualified.rpartition("::")[0]
        or not caller
        or caller.row is not link.caller
        or not target
        or target.row is not link.target
        or not (steps := _body(caller.node))
        or _text(steps[0]) != name + "()"
        or _rebound(caller.node, name)
        # The loop can run a second time through a local function value.
        or any(_text(n) == name for step in steps[1:] for n in _nodes(step, "identifier"))
        or any(
            _child(call, "function") in decls
            for step in steps[1:]
            for call in _nodes(step, "call_expression")
        )
        or _child(target.node, "parameters") != "()"
        or target.node.child_by_field_name("result")
        or len(body := _body(target.node)) != 1
    ):
        return False
    wrapper = decls.get(_dispatch(body[0]))
    return bool(
        wrapper
        and wrapper.row.path == target.row.path
        and wrapper.row.qualified.partition("::")[0] == target.row.qualified.partition("::")[0]
        and _protected(wrapper.node)
    )


def recovery_sites(catalog: FileCatalog, sources: Mapping[str, str]) -> frozenset[Link]:
    """Check the linked loop and its per-element wrapper in the same source file."""
    calls = [link for link in _calls(catalog) if "recover" in sources[link.target.path]]
    if not calls or len(calls) > 32:
        return frozenset()
    packages: dict[str, dict[str, _Decl]] = {}
    result = set()
    for link in calls:
        directory = link.target.path.rpartition("/")[0]
        if directory not in packages:
            package = {p: s for p, s in sources.items() if p.rpartition("/")[0] == directory}
            packages[directory] = go_loader(
                catalog, package, variants=go_variants(package), builtins=("recover", "nil")
            )()
        if _verified(link, packages[directory]):
            result.add(link)
    return frozenset(result)

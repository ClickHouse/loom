"""Select methods called on the instance named in a behavior question."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence

from server.code.app.search.python_bindings import (
    binding_counts,
    namespace_access,
    writes_attribute,
)
from server.code.domain.anchor import unnumbered
from server.code.domain.extract import py_member_reads
from server.code.domain.idents import spelled_names
from server.code.domain.symbol_body import python_function, retained_source_lines
from server.code.domain.units import CodeUnit, _python_class_without_doc_prefix

_Function = ast.FunctionDef | ast.AsyncFunctionDef
_BODY_CHARS = 4096
_HELPERS = 3
_OVERRIDES = {"__new__", "__getattribute__", "__setattr__"}
_HOOKS = _OVERRIDES | {"__init__"}


def _method(unit: CodeUnit, *, for_writes: bool = False) -> _Function | None:
    if (
        unit.kind != "function"
        or unit.granularity != "unit"
        or unit.elided
        or unit.start_line < 1
        or not 0 < len(unit.body) <= _BODY_CHARS
    ):
        return None
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines:
        return None
    source = "".join(lines)
    # A copied docstring is harmless. A missing decorator can change the receiver.
    if unit.body[: -len(source)].strip() not in source:
        return None
    fn = python_function(source)
    if not fn or fn.name != unit.symbol.rpartition("::")[2]:
        return None
    receiver = "self"
    if fn.decorator_list:
        # A class factory called by an instance can still change the class.
        # Inspect it for writes only. It cannot establish the instance.
        match fn.decorator_list:
            case [ast.Name(id="classmethod")] if for_writes:
                receiver = "cls"
            case _:
                return None
    # Both __name and _Owner__name can bind the same private attribute.
    if fn.name.startswith("_") and "__" in fn.name and not fn.name.endswith("__"):
        return None
    args = fn.args.posonlyargs or fn.args.args
    if not args or args[0].arg != receiver or binding_counts(ast.walk(fn))[receiver] != 1:
        return None
    if any(
        namespace_access(n)
        or (isinstance(n, ast.Attribute) and n.attr == "__class__")
        or isinstance(n, (ast.Lambda, ast.ClassDef))
        # A generator does not establish a call chain. Its writes still
        # count when we scan a helper for changes to the receiver.
        or (not for_writes and isinstance(n, ast.GeneratorExp))
        or (isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not fn)
        for n in ast.walk(fn)
    ):
        return None
    return fn


def _question(root: CodeUnit, fn: _Function, owner: str, query: str) -> str | None:
    """Return the setting to trace, or an empty string for a single call chain."""
    # The shared question parser imports search through the answer handlers.
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search import function_question as question

    if (
        not query.endswith("?")
        or not re.search(rf"\b{re.escape(owner)}\b", query)
        or any(mark in query for mark in ("```", "~~~", "->", "::"))
        or question._LOOKUP.search(query)
        or question._OTHER_SUBJECT.search(query)
        or question._ASSERTION.search(query)
        or question._asks_for_its_callers(query)
        or not question._call_context(query, [root], qualified=False)
        or called_names(query) - {fn.name}
    ):
        return None
    # A lower-case instance name is evidence only alongside the exact class name.
    name = re.escape(fn.name)
    members = list(re.finditer(rf"\b(?:(\w+)\.)?{name}\b", query))
    if (
        len(members) != 1
        or members[0][1] not in (None, owner, owner.lower())
        or query[: members[0].start()].endswith(".")
    ):
        return None
    query = re.sub(rf"\b{re.escape(owner.lower())}\.{name}\b", f"{owner}.{fn.name}", query)
    if question.named_function([root.symbol], query) != 0:
        return None
    fields = {a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)}
    fields.update(
        n.attr
        for n in ast.walk(fn)
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "self"
    )
    names, _ = spelled_names(query, 16)
    extra = set(names) - {(owner,), (fn.name,), (owner, fn.name)} - {(x,) for x in fields}
    if len(names) == 16:
        return None
    if not extra:
        return ""
    if len(extra) == 1 and len(key := extra.pop()) == 1 and key[0].isupper() and "_" in key[0]:
        return key[0]
    return None


def _calls(fn: _Function, *, include_discarded: bool = False) -> set[str]:
    # Defaults and annotations run at definition time. A standalone call
    # whose result is discarded need not explain the value the caller sees.
    nodes = list(ast.walk(ast.Module(body=fn.body, type_ignores=[])))
    discarded = {n.value for n in nodes if isinstance(n, ast.Expr)}
    return {
        n.func.attr
        for n in nodes
        if isinstance(n, ast.Call)
        and (include_discarded or n not in discarded)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "self"
    }


def _reads_setting(fn: _Function, key: str) -> bool:
    return any(
        isinstance(n, ast.Subscript)
        and isinstance(n.ctx, ast.Load)
        and isinstance(n.slice, ast.Constant)
        and n.slice.value == key
        for n in ast.walk(ast.Module(body=fn.body, type_ignores=[]))
    )


def _outline_source(outline: CodeUnit) -> str:
    text = _python_class_without_doc_prefix(outline).body
    if text.startswith("class "):
        return text
    # A prefixed string keeps its opening quotes in the copy ahead of the class.
    head = re.search(r"(?m)^class [^\n]*\n", text)
    if head and text[head.end() :].lstrip().startswith(text[: head.start()].strip()):
        return text[head.start() :]
    return ""


def _base(ranked: list[CodeUnit], scope: str) -> tuple[str, CodeUnit | None] | None:
    """A visible but unresolved base list makes the receiver uncertain."""
    root = ranked[0]
    outlines = [u for u in ranked if u.path == root.path and unnumbered(u.symbol) == scope]
    if not outlines:
        return "", None
    if len(outlines) != 1:
        return None
    outline = outlines[0]
    if (
        outline.kind != "class_skeleton"
        or outline.symbol != scope
        or outline.elided
        or len(outline.body) > _BODY_CHARS
        or not 0 < outline.start_line < root.start_line <= root.end_line <= outline.end_line
    ):
        return None
    module, _, owner = scope.rpartition("::")
    header = _outline_source(outline).partition("\n")[0]
    if re.fullmatch(rf"class\s+{re.escape(owner)}\s*(?:\(\s*\))?:\s*", header):
        return "", outline
    match = re.fullmatch(rf"class\s+{re.escape(owner)}\s*\(\s*(\w+)\s*\)\s*:\s*", header)
    if not match or match[1] == owner:
        return None
    return f"{module}::{match[1]}", outline


def _overload(stmt: ast.stmt, names: set[str]) -> bool:
    return (
        isinstance(stmt, ast.FunctionDef)
        and stmt.name in names
        and any(
            (isinstance(d, ast.Name) and d.id == "overload")
            or (
                isinstance(d, ast.Attribute)
                and d.attr == "overload"
                and isinstance(d.value, ast.Name)
                and d.value.id == "typing"
            )
            for d in stmt.decorator_list
        )
    )


def _outline_class(source: str, owner: str) -> ast.ClassDef | None:
    # Each method in a skeleton retains its first line, sometimes only
    # a partial signature. Replace it with a stub to parse class bindings
    # without treating parameters, calls, docstrings or comments as writes.
    text = re.sub(
        r"(?m)^([ \t]+)(?:async[ \t]+)?def[ \t]+(\w+)[ \t]*[(\[].*",
        r"\1def \2(): pass",
        source,
    )
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError):
        return None
    if len(body) != 1 or not isinstance(cls := body[0], ast.ClassDef) or cls.name != owner:
        return None
    return cls


def _conflicting_outline(outline: CodeUnit, members: list[CodeUnit], targets: set[str]) -> bool:
    if (
        outline.elided
        or len(outline.body) > _BODY_CHARS
        or unnumbered(outline.symbol) != outline.symbol
        or any(
            not 0 < outline.start_line < u.start_line <= u.end_line <= outline.end_line
            for u in members
        )
    ):
        return True
    cls = _outline_class(_outline_source(outline), outline.symbol.rpartition("::")[2])
    if cls is None:
        return True
    names = {u.symbol.rpartition("::")[2] for u in members}
    statements = [stmt for stmt in cls.body if not _overload(stmt, names)]
    nodes = py_member_reads._binding_nodes(ast.Module(body=statements, type_ignores=[]))
    counts = binding_counts(nodes)
    headers = {stmt.name for stmt in statements if isinstance(stmt, ast.FunctionDef)}
    return bool(
        not names <= headers
        or any(counts[name] != 1 for name in names)
        # A class binding can override an inherited target. A mention cannot.
        or ((_HOOKS | targets) - names) & counts.keys()
        or writes_attribute(nodes, names | targets)
    )


def _unchanged(
    ranked: list[CodeUnit],
    methods: dict[str, list[int]],
    chain: list[_Function],
    hidden: Sequence[CodeUnit],
    *,
    read_method: Callable[[CodeUnit], _Function | None] = _method,
    settings: frozenset[str] = frozenset(),
) -> bool:
    # An earlier method or the constructor can replace a later call's target.
    names = {f.name for f in chain}
    if names & _calls(chain[-1]):
        return False
    constructors = methods.get("__init__", [])
    if len(constructors) > 1 or methods.keys() & _OVERRIDES:
        return False
    if constructors:
        constructor = _method(ranked[constructors[0]])
        if not constructor:
            return False
        chain = [constructor, *chain]
    # A discarded result does not make a call free of side effects. Check
    # visible direct callees once, without expanding the chain recursively.
    others = set().union(*(_calls(fn, include_discarded=True) for fn in chain)) - names
    if settings and "__init__" in others:
        return False
    indices = [i for call in others for i in methods.get(call, ())]
    if len(indices) > 12:
        return False
    # A hidden continuation or second definition can write the attribute
    # even when the first visible part of the discarded call does not.
    checked = {unnumbered(ranked[i].symbol) for i in indices}
    if checked and any(
        u.path == ranked[0].path and unnumbered(u.symbol) in checked for u in hidden
    ):
        return False
    for i in indices:
        if not (other := read_method(ranked[i])):
            return False
        chain = [*chain, other]
    # Only the initial constructor may set the options that connect two readers.
    protected = names | settings
    return not any(
        writes_attribute(ast.walk(fn), names if fn.name == "__init__" else protected)
        for fn in chain
    )


def _replaced(unit: CodeUnit, declarations: dict[str, dict[int, str]], targets: set[str]) -> bool:
    """A module import or assignment can replace a class or one of its methods."""
    if unit.kind not in {"other", "file_header"} or not any(n in unit.body for n in declarations):
        return False
    if unit.elided or len(unit.body) > _BODY_CHARS:
        return True
    if not declarations.keys() & set(re.findall(r"\w+", unit.body)):
        return False
    # A header on its own has no suite to parse. Require the exact source line.
    if any(headers.get(unit.start_line) == unit.body.strip() for headers in declarations.values()):
        return False
    try:
        nodes = py_member_reads._binding_nodes(ast.parse(unit.body))
    except (SyntaxError, ValueError, RecursionError):
        return True
    # A class header can also occur as a file-level snippet at the very same line.
    outside = [
        node
        for node in nodes
        if not (
            isinstance(node, ast.ClassDef)
            and unit.start_line + node.lineno - 1 in declarations.get(node.name, {})
        )
    ]
    return bool(
        declarations.keys() & binding_counts(outside).keys()
        or writes_attribute(outside, targets | _HOOKS)
    )


def _consistent_outlines(
    ranked: list[CodeUnit], hidden: Sequence[CodeUnit], owners: set[str], indices: list[int]
) -> bool:
    root = ranked[0]
    targets = {ranked[i].symbol.rpartition("::")[2] for i in indices}
    scopes = {ranked[i].symbol.rpartition("::")[0] for i in indices}
    declarations = {
        scope.rpartition("::")[2]: {
            u.start_line: _outline_source(u).partition("\n")[0].strip()
            for u in ranked
            if u.path == root.path and u.symbol == scope and len(u.body) <= _BODY_CHARS
        }
        for scope in scopes
    }
    # A hidden constructor can replace even a method defined in the subclass.
    for unit in hidden:
        if unit.path != root.path:
            continue
        symbol = unnumbered(unit.symbol)
        parent, _, leaf = symbol.rpartition("::")
        if symbol in owners or (parent in owners and leaf in _HOOKS):
            return False
    for unit in ranked:
        if unit.path == root.path and _replaced(unit, declarations, targets):
            return False
        if (
            unit.kind != "class_skeleton"
            or unit.path != root.path
            or unnumbered(unit.symbol) not in owners
        ):
            continue
        members = [
            ranked[i] for i in indices if ranked[i].symbol.rpartition("::")[0] == unit.symbol
        ]
        required = targets if unit.symbol == root.symbol.rpartition("::")[0] else set()
        if _conflicting_outline(unit, members, required):
            return False
    return True


def select_receiver(
    ranked: list[CodeUnit], query: str, hidden: Sequence[CodeUnit] = ()
) -> tuple[int, ...]:
    """Keep the leading method and its short chain of same-file instance calls."""
    if len(ranked) < 2:
        return ()
    root = ranked[0]
    scope, _, name = root.symbol.rpartition("::")
    owner = scope.rpartition("::")[2]
    if (
        not root.path.endswith(".py")
        or scope.count("::") != 1
        or not owner.isidentifier()
        or not name.isidentifier()
        or owner not in query
        or name not in query
        or not (fn := _method(root))
    ):
        return ()
    query = " ".join(query.split())
    key = _question(root, fn, owner, query)
    if key is None or (context := _base(ranked, scope)) is None:
        return ()
    base, outline = context
    owners = {scope, base} - {""}
    methods: dict[str, list[int]] = {}
    words = set(re.findall(r"\w+", query)) - {name}
    for i, unit in enumerate(ranked[1:], 1):
        parent, _, leaf = unnumbered(unit.symbol).rpartition("::")
        if unnumbered(parent).endswith(f"::{owner}") and leaf == name:
            return ()
        if (
            unit.kind == "class_skeleton"
            and leaf == owner
            and (unit.path != root.path or unit.symbol != scope)
        ):
            return ()
        if unit.path != root.path:
            continue
        # A base method can mutate the instance even when it cannot be promoted.
        if parent in owners:
            if leaf in words:
                return ()
            methods.setdefault(leaf, []).append(i)
    selected = [0]
    chain = [fn]
    for _ in range(_HELPERS):
        calls = _calls(fn)
        if name in calls or len(calls) > 12:
            return ()
        # Missing candidates do not make one of several calls more relevant.
        if not key and len(chain) == 1 and len(calls) != 1:
            return ()
        candidates = [i for call in calls for i in methods.get(call, ())]
        if key:
            candidates = [i for i in candidates if key in ranked[i].body]
        else:
            candidates = [i for i in candidates if ranked[i].symbol.rpartition("::")[0] == scope]
        if len(candidates) != 1:
            break
        index = candidates[0]
        unit = ranked[index]
        if (
            index in selected
            or not (fn := _method(unit))
            or len(methods[fn.name]) != 1
            or any(
                unit.start_line <= ranked[i].end_line and ranked[i].start_line <= unit.end_line
                for i in selected
            )
        ):
            return ()
        if unit.symbol != f"{scope}::{fn.name}" and (
            not outline or unit.end_line >= outline.start_line
        ):
            return ()
        if key and not _reads_setting(fn, key):
            return ()
        selected.append(index)
        chain.append(fn)
        if key:
            break
    if len(selected) == 1 or not _unchanged(ranked, methods, chain, hidden):
        return ()
    indices = selected + methods.get("__init__", [])
    if not _consistent_outlines(ranked, hidden, owners, indices):
        return ()
    return tuple(selected)

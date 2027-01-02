"""Keep an instance operation with the methods a constructor installs on that object."""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import chain
from typing import Any, NamedTuple

from server.code.app.search.priors import is_generated_file
from server.code.app.search.private_result import _method, _returned
from server.code.app.search.script_evidence import (
    _LOOKUP,
    _MAX_BODY,
    _MAX_READS,
    _MAX_UNITS,
    _NON_CODE,
    _children,
    _only,
    _production_path,
    parse_script,
)
from server.code.app.search.script_factories import _checked
from server.code.app.search.script_options import _Function, _parse, _runtime_field
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import _ELIDE_MARKER, continuation_prefix
from server.code.domain.extract.lang_typescript_imports import import_candidates
from server.code.domain.extract.lang_typescript_nodes import _WRAPPERS, _unwrap
from server.code.domain.extract.package_keys import ts_import_bindings
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.ts_config import strip_comments
from server.code.domain.units import CodeUnit

_TYPE_DECLARATION = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:interface|type|declare)\s")
_BINDING = re.compile(
    r"`\s*const\s+([a-z]\w*)\s*=\s*new\s+([A-Z]\w*)\s*\(\s*(\{[^`]*\})\s*\)\s*;?\s*`"
)
_CALL = re.compile(r"""`\s*([a-z]\w*)\.([a-z]\w*)\(\s*(?:'[^'\\]*'|"[^"\\]*"|\d+)?\s*\)\s*;?\s*`""")
_ELIDED_METHOD = re.compile(
    rb"(?m)^[ \t]*\S+[^\n]*\n" + re.escape(_ELIDE_MARKER["typescript"].rstrip().encode()) + rb"$"
)


class _Example(NamedTuple):
    owner: str
    options: str
    first: str
    second: str
    subject: str


def _example(query: str) -> _Example | None:
    from server.code.app.search.function_question import asks_for_behavior_source

    if (
        len(query) > 2048
        or not query.endswith("?")
        or "const " not in query
        or "new " not in query
        or len(bindings := list(_BINDING.finditer(query))) != 1
        or len(calls := list(_CALL.finditer(query))) != 2
    ):
        return None
    binding = bindings[0]
    instance, owner, options = binding.groups()
    first, second = calls
    if (
        binding.end() > first.start()
        or first[1] != instance
        or second[1] != instance
        or first[2] == second[2]
        or len(re.findall(rf"\b{instance}\b", query)) != 3
        or len(re.findall(rf"\b{owner}\b", query)) != 1
        or not asks_for_behavior_source(query)
        or _LOOKUP.search(query)
    ):
        return None
    # In an ordered example, "and call" can describe the next step. Keep
    # the original question for any request to find callers or definitions.
    subject = query
    for call in reversed(calls):
        subject = (
            re.sub(r"\band call\s+$", "and evaluate ", subject[: call.start()])
            + subject[call.start() :]
        )
    return _Example(owner, options, first[2], second[2], subject)


def _positive(path: str, literal: str) -> set[bytes]:
    tree = parse_script(path, f"({literal})".encode())
    if not tree or tree.root_node.has_error or not (stmt := _only(tree.root_node)):
        return set()
    expression = _only(stmt)
    if not expression or not (obj := _only(expression)) or obj.type != "object":
        return set()
    found: set[bytes] = set()
    seen: set[bytes] = set()
    for pair in _children(obj):
        if (
            pair.type != "pair"
            or not (key := pair.child_by_field_name("key"))
            or key.type != "property_identifier"
            or key.text in seen
            or key.text == b"__proto__"
            or not (value := pair.child_by_field_name("value"))
        ):
            return set()
        seen.add(key.text)
        if value.type == "number" and re.fullmatch(rb"[1-9]\d{0,8}", value.text):
            found.add(key.text)
    return found


def _outline(parts: list[CodeUnit], kind: str, owner: str) -> tuple[int, int] | None:
    """Check both declarations. Methods of a merged namespace and class share a scope."""
    if not 1 <= len(parts) <= _MAX_READS:
        return None
    parts.sort(key=lambda u: u.start_line)
    start = parts[0].start_line
    end = start - 1
    for i, u in enumerate(parts):
        if (
            not u.unit_id
            or u.namespace
            or u.elided
            or u.granularity != "unit"
            or not 0 < len(u.body) <= _MAX_BODY
            or not 0 < u.start_line == end + 1 <= u.end_line
            or u.body.startswith(continuation_prefix("//")) != bool(i)
        ):
            return None
        end = u.end_line
    header = _NON_CODE.sub(" ", parts[0].body).strip()
    if not re.match(rf"(?:export\s+(?:default\s+)?)?{kind}\s+{owner}\b", header):
        return None
    return (start, end) if parts[-1].body.rstrip().endswith("}") else None


def _class_range(
    pool: list[CodeUnit], owner: str, scope: str, cls: CodeUnit
) -> tuple[int, int] | None:
    classes = []
    namespace = []
    for u in pool:
        if u.kind != "class_skeleton" or bare_name(unnumbered(u.symbol)) != owner:
            continue
        if u.path != cls.path:
            return None
        if u.symbol == cls.symbol:
            classes.append(u)
        elif u.symbol == scope:
            namespace.append(u)
        else:
            return None
    span = _outline(classes, "class", owner)
    if namespace:
        prefix = _outline(namespace, "namespace", owner)
        if not prefix or not span or prefix[1] >= span[0]:
            return None
    return span


def _flag(ctor: _Function, positive: set[bytes]) -> set[bytes]:
    """The tested value must come from a constructor option the example enables."""
    param = _only(ctor.body.parent.child_by_field_name("parameters"))
    if not param or not (steps := _children(ctor.body)):
        return set()
    arg = param.child_by_field_name("pattern") or param
    first = steps[0]
    if (
        arg.type != "identifier"
        or first.type != "lexical_declaration"
        or first.child_by_field_name("kind").type != "const"
        or not (decl := _only(first))
        or not (source := decl.child_by_field_name("value"))
        or source.type != "identifier"
        or source.text != arg.text
        or not (pattern := decl.child_by_field_name("name"))
        or pattern.type != "object_pattern"
    ):
        return set()
    flags = set()
    for node in _children(pattern):
        if node.type == "object_assignment_pattern":
            node = node.child_by_field_name("left")
        if node.type == "shorthand_property_identifier_pattern" and node.text in positive:
            flags.add(node.text)
    return flags


def _activated(ctor: _Function, helper: str, positive: set[bytes]) -> bool:
    flags = _flag(ctor, positive)
    if not flags or len(sites := ctor.arguments(helper)) != 1 or _children(sites[0]):
        return False
    statement = sites[0].parent.parent
    if statement.type != "expression_statement":
        return False
    block = statement.parent
    if block.type != "statement_block":
        return False
    branch = block.parent
    if (
        branch.type != "if_statement"
        or branch.parent != ctor.body
        or branch.child_by_field_name("consequence") != block
        or branch.child_by_field_name("alternative")
        or not (test := _only(branch.child_by_field_name("condition")))
        or test.type != "binary_expression"
        or test.child_by_field_name("operator").type != "!=="
        or test.child_by_field_name("left").text not in flags
        or test.child_by_field_name("right").text != b"0"
    ):
        return False
    return not any(n.type == "return_statement" for n in named_descendants(ctor.body))


def _output_field(expr: Any, body: Any) -> bool:
    """Allow the caller to report the instance on a field it never reads back."""
    if expr.type != "assignment_expression" or expr.parent.type != "expression_statement":
        return False
    left = expr.child_by_field_name("left")
    if left.type != "member_expression" or left.child_by_field_name("object").type != "identifier":
        return False
    field = left.child_by_field_name("property")
    return not any(
        n.type == "subscript_expression" or (n != field and n.text == field.text)
        for n in named_descendants(body)
    )


def _stable(
    function: _Function, assigned: dict[str, Any], protected: set[str], *, caller: bool
) -> bool:
    from server.code.app.search.continued_hit import _write

    # An async or generator method can run the assignment after the caller
    # checks its result, or never run it at all.
    if any(c.type in {"async", "*"} for c in function.body.parent.children):
        return False
    for receiver in named_descendants(function.body):
        if receiver.type != "this":
            continue
        node = receiver.parent
        while node.type in _WRAPPERS:
            node = node.parent
        # Passing the receiver to another call or saving it as an alias
        # can replace a method without an explicit write through this.
        if caller and _output_field(node, function.body):
            continue
        if (
            node.type not in {"member_expression", "subscript_expression"}
            or _unwrap(node.child_by_field_name("object")) != receiver
        ):
            return False
        if not _write(node):
            continue
        if node.type == "subscript_expression":
            return False
        name = node.child_by_field_name("property").text.decode()
        if name in protected and assigned.get(name) != node:
            return False
    return True


def _executed(body: Any, *, installer: bool) -> Iterator[Any]:
    # A setup method can keep a callback for later in an installed method
    # or call it during construction. Follow local uses in either source order.
    waiting: dict[bytes, list[Any]] = {}
    used: set[bytes] = set()
    pending = list(body.named_children)
    while pending:
        node = pending.pop()
        if installer and node.type in {"identifier", "shorthand_property_identifier"}:
            if (
                node.parent.type != "variable_declarator"
                or node.parent.child_by_field_name("name") != node
            ):
                used.add(node.text)
                pending.extend(waiting.pop(node.text, ()))
        if node.type == "arrow_function":
            parent = node.parent
            while parent.type in {"ternary_expression", "parenthesized_expression"}:
                parent = parent.parent
            if installer and parent.type == "variable_declarator":
                name = parent.child_by_field_name("name")
                if name.type == "identifier" and name.text not in used:
                    waiting.setdefault(name.text, []).append(node)
                    continue
            if parent.type == "assignment_expression":
                left = parent.child_by_field_name("left")
                if (
                    left.type == "member_expression"
                    and left.child_by_field_name("object").type == "this"
                ):
                    continue
        yield node
        pending.extend(node.named_children)


def _receiver_calls(body: Any, *, installer: bool = False, helper: bool = False) -> set[str] | None:
    """Find direct calls on this instance and reject helpers that can abort setup."""
    calls: set[str] = set()
    for node in _executed(body, installer=installer):
        if helper and node.type == "throw_statement":
            return None
        if node.type != "call_expression":
            continue
        fn = _unwrap(node.child_by_field_name("function"))
        if fn.type not in {"member_expression", "subscript_expression"}:
            continue
        obj = _unwrap(fn.child_by_field_name("object"))
        if obj.type != "this":
            continue
        if fn.type != "member_expression":
            return None
        calls.add(fn.child_by_field_name("property").text.decode())
    return calls


def _runtime_source(unit: CodeUnit) -> bool:
    if unit.kind != "class_skeleton":
        return unit.kind == "function"
    # An exported object can hold constructor limits. Interfaces have no values.
    return _production_path(unit.path) and (
        len(unit.body) > _MAX_BODY or not _TYPE_DECLARATION.match(strip_comments(unit.body))
    )


def _field_values(pool: list[CodeUnit], cls: CodeUnit) -> tuple[list[Any], bool] | None:
    """Recover initializer expressions across the checked parts of one class."""
    parts = sorted(
        (
            u
            for u in pool
            if u.kind == "class_skeleton" and u.path == cls.path and u.symbol == cls.symbol
        ),
        key=lambda u: u.start_line,
    )
    start = sum(len(u.body.encode()) + 1 for u in parts if u.start_line < cls.start_line)
    end = start + len(cls.body.encode())
    # A method outline keeps just the first line of its signature. Blank the
    # stub at the same byte offsets so a split value can protect its ranked part.
    source = b"\n".join(u.body.encode() for u in parts)
    source = _ELIDED_METHOD.sub(lambda m: b" " * len(m[0]), source)
    tree = parse_script(cls.path, source)
    if not tree or tree.root_node.has_error:
        return None
    values = [
        value
        for node in named_descendants(tree.root_node)
        if node.type in {"public_field_definition", "field_definition"}
        and (value := node.child_by_field_name("value"))
    ]
    return values, any(v.start_byte < end and v.end_byte > start for v in values)


def _helper_names(
    pool: list[CodeUnit], cls: CodeUnit, values: list[Any], *methods: _Function
) -> set[str] | None:
    """A check can run through a field, a local alias or a callback."""
    sources = [u for u in pool[:_POOL_KEEP] if _runtime_source(u)]
    names = {bare_name(unnumbered(u.symbol)) for u in sources}
    headers = [u.body for u in pool if u.path == cls.path and u.kind == "file_header"]
    if sum(map(len, headers)) > _MAX_READS * _MAX_BODY:
        return None
    aliases: set[tuple[str, str]] = set()
    for header in headers:
        for binding in ts_import_bindings(strip_comments(header), []):
            defaults = {local for name, local, _ in binding.named if name == "default"}
            if binding.default:
                defaults.add(binding.default)
            if defaults:
                # The default export need not have the local name.
                paths = set(import_candidates(cls.path, binding.spec))
                aliases.update(
                    (bare_name(unnumbered(u.symbol)), local)
                    for u in sources
                    if u.path in paths
                    for local in defaults
                )
            aliases.update(
                (name, local) for name, local, _ in binding.named if name in names and name != local
            )
    # Parameter defaults execute before the body. A string can supply a
    # computed key even when the member access uses a local variable.
    reads: set[str] = set()
    for scope in [*values, *(method.body.parent for method in methods)]:
        keys: set[bytes] = set()
        literals: list[tuple[bytes, str]] = []
        for node in chain((scope,), named_descendants(scope)):
            if not _runtime_field(node, scope):
                continue
            if node.type in {"identifier", "property_identifier", "shorthand_property_identifier"}:
                reads.add(node.text.decode())
            elif node.type == "subscript_expression":
                index = _unwrap(node.child_by_field_name("index"))
                if index and index.type in {"string", "template_string"}:
                    reads.add(index.text[1:-1].decode())
                elif index and index.type == "identifier":
                    keys.add(index.text)
            elif node.type == "variable_declarator":
                name = node.child_by_field_name("name")
                value = _unwrap(node.child_by_field_name("value"))
                if name and value and value.type in {"string", "template_string"}:
                    literals.append((name.text, value.text[1:-1].decode()))
        reads.update(text for key, text in literals if key in keys)
    return reads | {name for name, local in aliases if local in reads}


def _other_methods(
    st: _SearchState,
    pool: list[CodeUnit],
    cls: CodeUnit,
    span: tuple[int, int],
    setup: set[str],
    worker: set[str],
) -> list[_Function] | None:
    # Require every setup call. For the worker, check the other methods
    # present in the pool without requiring source for every predicate.
    prefix = unnumbered(cls.symbol) + "::"
    required = {prefix + name for name in setup}
    names = required | {prefix + name for name in worker}
    methods: dict[str, _Function] = {}
    for unit in pool:
        if unit.path != cls.path or (symbol := unnumbered(unit.symbol)) not in names:
            continue
        if (
            len(methods) + 5 >= _MAX_READS
            or symbol in methods
            or unit.kind != "function"
            or unit.symbol != symbol
            or not span[0] < unit.start_line <= unit.end_line <= span[1]
            or not (source := _method([unit]))
            or not (method := _parse(source, st.result.budget))
            or _receiver_calls(method.body, helper=True) != set()
        ):
            return None
        methods[symbol] = method
    return list(methods.values()) if required <= methods.keys() else None


def _assignments(initializer: _Function) -> dict[str, Any]:
    assigned: dict[str, Any] = {}
    for step in _children(initializer.body):
        if step.type in {"lexical_declaration", "variable_declaration"}:
            continue
        if step.type != "expression_statement" or not (expr := _only(step)):
            return {}
        if expr.type != "assignment_expression" or not (left := expr.child_by_field_name("left")):
            return {}
        if left.type != "member_expression" or left.child_by_field_name("object").type != "this":
            continue
        prop = left.child_by_field_name("property").text.decode()
        if prop in assigned:
            return {}
        if expr.child_by_field_name("right").type == "arrow_function":
            assigned[prop] = left
    return assigned


def _installed(
    initializer: _Function,
    assigned: dict[str, Any],
    target: str,
    worker: _Function,
    ctor: _Function,
    caller: _Function,
    others: list[_Function],
) -> bool:
    """The same initializer must install the second call and a private call made by the first."""
    dependencies = {name for name in assigned if name.startswith("#") and worker.arguments(name)}
    first = caller.body.parent.child_by_field_name("name").text.decode()
    if first in assigned or target not in assigned or not dependencies:
        return False
    # The worker invokes these arrows after construction. Another call
    # from an arrow could replace the method used by the next operation.
    if any(
        _receiver_calls(assigned[name].parent.child_by_field_name("right")) != set()
        for name in {*dependencies, target}
    ):
        return False
    protected = {*dependencies, first, target}
    return all(
        _stable(fn, assigned, protected, caller=fn is caller)
        for fn in (initializer, worker, ctor, caller, *others)
    )


def _trace(
    st: _SearchState, pool: list[CodeUnit], cls: CodeUnit, example: _Example
) -> tuple[tuple[int, ...], set[str], bool] | tuple[()]:
    scope = unnumbered(cls.symbol)
    span = _class_range(pool, example.owner, scope, cls)
    if not span or not (positive := _positive(cls.path, example.options)):
        return ()
    prefix = scope + "::"
    # The public method returns a private call. Its dependency and the
    # second public method must both be installed on this receiver.
    private = "#" + example.first
    names = {"constructor", example.first, private, example.second}
    found: dict[str, int] = {}
    installers = []
    member = re.compile(rf"\bthis\s*\.\s*{example.second}\s*=(?!=)")
    for i, u in enumerate(pool):
        if u.kind != "function" or u.path != cls.path or not u.symbol.startswith(prefix):
            continue
        name = u.symbol[len(prefix) :]
        if unnumbered(name) in names:
            if name in found or name not in names:
                return ()
            found[name] = i
        if len(u.body) <= _MAX_BODY and member.search(u.body):
            installers.append(i)
    if found.keys() != names or len(installers) != 1:
        return ()
    installer = installers[0]
    helper = bare_name(pool[installer].symbol)
    first, worker = found[example.first], found[private]
    selected = (first, worker, installer)
    if (
        not re.fullmatch(r"#[a-zA-Z_]\w*", helper)
        or helper in names
        or any(i >= _POOL_KEEP or pool[i].via != "both" for i in selected)
        # Another method on this class may change the state observed by
        # either call. Keep it when it already ranks on the first page.
        or any(
            i not in selected
            and u.kind == "function"
            and u.path == cls.path
            and u.symbol.startswith(prefix)
            for i, u in enumerate(pool[:_FIRST_PAGE])
        )
        or any(
            u is not pool[installer]
            and u.path == cls.path
            and unnumbered(u.symbol) == prefix + helper
            for u in pool
        )
    ):
        return ()
    methods = {}
    end = span[0]
    for i in sorted([*found.values(), installer], key=lambda p: pool[p].start_line):
        u = pool[i]
        if not end < u.start_line <= u.end_line <= span[1] or not (unit := _method([u])):
            return ()
        end = u.end_line
        methods[i] = unit
    deadline = st.result.budget
    if (
        not (entry := _returned(methods[first], private, st))
        or not (ctor := _parse(methods[found["constructor"]], deadline))
        or not _activated(ctor, helper, positive)
        or not (init := _parse(methods[installer], deadline))
        or _receiver_calls(init.body, installer=True, helper=True) != set()
        or _receiver_calls(entry.method.body) != {private}
        or not (body := _parse(methods[worker], deadline))
        or not _parse(methods[found[example.second]], deadline)
        or not (assigned := _assignments(init))
        or (setup := _receiver_calls(ctor.body)) is None
        or helper not in setup
        or (calls := _receiver_calls(body.body)) is None
    ):
        return ()
    others = _other_methods(st, pool, cls, span, setup - {helper}, calls - assigned.keys())
    if others is None or not _installed(
        init, assigned, example.second, body, ctor, entry.method, others
    ):
        return ()
    if not (fields := _field_values(pool, cls)):
        return ()
    values, visible = fields
    helpers = _helper_names(pool, cls, values, ctor, init, entry.method, body, *others)
    if helpers is None:
        return ()
    # An option may supply a callback that reads an exported object directly.
    helpers.update(re.findall(r"[\w$]+", _NON_CODE.sub(" ", example.options)))
    return selected, helpers, visible


async def installed_methods(
    st: _SearchState, ranked: list[CodeUnit], duplicates: list[CodeUnit], query: str
) -> tuple[tuple[int, ...], str, tuple[int, ...]] | None:
    from server.code.app.search.function_question import group_subject

    root = ranked[0]
    page = ranked[:_FIRST_PAGE]
    if (
        len(ranked) < _POOL_KEEP
        or len(ranked) + len(duplicates) > _MAX_UNITS
        or root.kind != "class_skeleton"
        or len(st.definition_rows) != 1
        or st.definition_rows[0].get("scope") != root.symbol
        or st.definition_rows[0].get("path") != root.path
        or not _production_path(root.path)
        or is_generated_file(root.path)
        or not (example := _example(query))
        or bare_name(unnumbered(root.symbol)) != example.owner
    ):
        return None
    owners = tuple(
        i
        for i, u in enumerate(page)
        if u.kind == "class_skeleton"
        and u.path == root.path
        and unnumbered(u.symbol) == unnumbered(root.symbol)
    )
    if not 1 <= len(owners) <= 2:
        return None
    cls = page[owners[-1]]
    if cls.via != "both":
        return None
    match = await _checked(
        st, lambda: _trace(st, [*ranked, *duplicates], cls, example), "installed methods"
    )
    if not match:
        return None
    selected, helpers, visible = match
    if not group_subject(example.subject, page, tuple(ranked[i].unit_id for i in selected)):
        return None
    # A longer page can already contain constructor checks or another
    # implementation. Keep those positions even when grouping the calls.
    prefix = unnumbered(cls.symbol) + "::"
    protected = tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if i not in selected
        and i not in owners
        and (
            (u.kind == "function" and u.path == cls.path and u.symbol.startswith(prefix))
            or (bare_name(unnumbered(u.symbol)) in helpers and _runtime_source(u))
        )
    )
    # A split class has only one ranked part. Other parts stay in duplicates.
    if visible:
        protected = (*protected, owners[-1])
    return selected, example.subject, protected

"""Find JavaScript or TypeScript functions that supply a result or its methods."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any, NamedTuple

from server.code.app.search.priors import _noise_path, is_generated_file
from server.code.app.search.script_evidence import (
    _CALL,
    _LOOKUP,
    _MAX_BODY,
    _MAX_READS,
    _MAX_UNITS,
    _children,
    _code,
    _only,
    _production,
    _production_path,
    parse_script,
)
from server.code.app.search.script_options import _parse, option_fields, select_options
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_typescript_nodes import _grammar_for, _unwrap
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_call_sites import _FUNCTIONS, ScriptCalls
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit
from server.observability import degradations

# Only shortlist calls that could populate the returned object. The grammar
# checks the assignment and the binding before search can move a result.
_ITEM = re.compile(r"\[\s*\w+\s*\]\s*=\s*(\w+)\s*(?:<[^;(){}]{1,128}>)?\s*\(")


class _Function(NamedTuple):
    steps: list[Any]
    calls: ScriptCalls
    first: int

    def result(self) -> Any:
        if self.steps and self.steps[-1].type == "return_statement":
            return _unwrap(_only(self.steps[-1]))
        return None

    def other_returns(self, allowed: list[Any]) -> bool:
        # Walk only this function. A nested callback can return any value.
        pending = self.steps[:-1]
        while pending:
            node = pending.pop()
            if node.type == "return_statement" and node not in allowed:
                return True
            if node.type not in _FUNCTIONS:
                pending.extend(_children(node))
        return False

    def returned_object(self, uses: list[Any]) -> Any:
        result = self.result()
        if not result or result.type != "identifier":
            return None
        # Rebinding or handing the object to other code can replace a property.
        sites = self.calls._occurrences(result.text)
        if not sites or sites[1:] != [*uses, result]:
            return None
        decl = sites[0].parent
        if decl.type != "variable_declarator" or decl.child_by_field_name("name") != sites[0]:
            return None
        step = decl.parent
        kind = step.child_by_field_name("kind")
        if not kind or kind.type != "const" or step not in self.steps:
            return None
        value = _unwrap(decl.child_by_field_name("value"))
        return value if value and value.type == "object" else None


def factory_declaration(
    unit: CodeUnit, duplicates: list[CodeUnit]
) -> tuple[Any, ScriptCalls, int] | None:
    """Parse one bounded declaration, with physical line numbers across chunks."""
    parts = [unit, *(u for u in duplicates if u.path == unit.path and u.symbol == unit.symbol)]
    if len(parts) > 4 or sum(len(u.body) for u in parts) > 2 * _MAX_BODY:
        return None
    parts.sort(key=lambda u: u.start_line)
    if parts[0].body.startswith(continuation_prefixes()):
        return None
    chunks = []
    for u in parts:
        if u.namespace or u.elided or u.granularity != "unit" or u.start_line < 1:
            return None
        lines = retained_source_lines(
            dict(content=u.body, start_line=u.start_line, end_line=u.end_line)
        )
        if not lines:
            return None
        chunks.append("".join(lines).removesuffix("\n"))
    source = "\n".join(chunks).encode()
    if b"\\u" in source or re.search(rb"\b(?:eval|with)\s*\(", source):
        return None
    tree = parse_script(unit.path, source)
    if not tree or tree.root_node.has_error or not (node := _only(tree.root_node)):
        return None
    if node.type == "export_statement":
        node = node.child_by_field_name("declaration")
    if not node:
        return None
    file = ParsedFile(path=unit.path, lang=_grammar_for(unit.path), tree=tree, source=source)
    return node, ScriptCalls(file), parts[0].start_line


def _function(unit: CodeUnit, duplicates: list[CodeUnit]) -> _Function | None:
    if not (declaration := factory_declaration(unit, duplicates)):
        return None
    node, calls, first = declaration
    if (
        node.type != "function_declaration"
        or not (name := node.child_by_field_name("name"))
        or name.text != bare_name(unit.symbol).encode()
    ):
        return None
    if calls._occurrences(name.text) != [name]:
        return None
    return _Function(_children(node.child_by_field_name("body")), calls, first)


def _populates(factory: _Function, name: str) -> bool:
    """A same-file helper supplies a value, even inside a loop or conditional."""
    writes = []
    direct = []
    for site in factory.calls._occurrences(name.encode()) or []:
        call = site.parent
        if call.type != "call_expression" or call.child_by_field_name("function") != site:
            return False
        assignment = call.parent
        if assignment.type == "return_statement":
            # A single callback can be returned directly by the same helper.
            direct.append(assignment)
            continue
        if (
            assignment.type != "assignment_expression"
            or assignment.child_by_field_name("right") != call
        ):
            return False
        target = assignment.child_by_field_name("left")
        if target.type != "subscript_expression":
            return False
        # A call inside a callback belongs to that callback, even if it
        # captures this factory's local object.
        stmt = assignment.parent
        while stmt and stmt.type in {
            "expression_statement",
            "statement_block",
            "if_statement",
            "for_in_statement",
            "for_statement",
            "else_clause",
        }:
            if stmt in factory.steps:
                break
            stmt = stmt.parent
        else:
            return False
        writes.append(target.child_by_field_name("object"))
    obj = factory.returned_object(writes) if len(writes) == 1 else None
    return bool(obj and not _children(obj) and not factory.other_returns(direct))


def interface_members(outline: CodeUnit, method: str) -> list[Any]:
    # A short method body can survive in a class outline. Only a direct
    # interface signature leaves the implementation to another result.
    tree = parse_script(outline.path, _code(outline).encode())
    if not tree or tree.root_node.has_error or not (node := _only(tree.root_node)):
        return []
    if node.type == "export_statement":
        node = node.child_by_field_name("declaration")
    if not node or node.type != "interface_declaration":
        return []
    name = node.child_by_field_name("name")
    if not name or name.text != bare_name(outline.symbol).encode():
        return []
    members = _children(node.child_by_field_name("body"))
    matching = [
        child
        for child in members
        if (key := child.child_by_field_name("name")) and key.text == method.encode()
    ]
    return members if len(matching) == 1 and matching[0].type == "method_signature" else []


def nested_declaration(
    factory: _Function, unit: CodeUnit, owner: str, method: str
) -> tuple[Any, Any] | None:
    """The ranked part must include the whole function used by the shorthand property."""
    result = factory.result()
    if not result or result.text != owner.encode():
        return None
    obj = factory.returned_object([])
    sites = factory.calls._occurrences(method.encode())
    if not obj or not sites or len(sites) != 2:
        return None
    name, prop = sites
    fn = name.parent
    if (
        fn.type != "function_declaration"
        or fn not in factory.steps
        or fn.child_by_field_name("name") != name
        or prop.type != "shorthand_property_identifier"
        or prop.parent != obj
        or factory.first + fn.start_point[0] < unit.start_line
        or factory.first + fn.end_point[0] > unit.end_line
        or any(member.type == "spread_element" for member in _children(obj))
    ):
        return None
    return fn, prop


def _method(factory: _Function, unit: CodeUnit, owner: str, method: str) -> bool:
    decl = nested_declaration(factory, unit, owner, method)
    if not decl or factory.other_returns([]):
        return False
    _, prop = decl
    # A computed name, quoted escape or spread after the shorthand can
    # overwrite it. Only ordinary, different property names are conclusive.
    for member in _children(prop.parent):
        if member.start_byte <= prop.start_byte or member.type == "shorthand_property_identifier":
            continue
        key = member.child_by_field_name("key") or member.child_by_field_name("name")
        if not key or key.type != "property_identifier" or key.text == prop.text:
            return False
    return True


def _may_replace(unit: CodeUnit, *names: str) -> bool:
    # Fragments can start or end inside a statement. A write and a
    # reference in one fragment are enough to leave the order alone.
    body = unit.body
    if len(body) > _MAX_BODY or "\\u" in body or re.search(r"\b(?:eval|with)\s*\(", body):
        return True
    return any(name in body for name in names) and bool(re.search(r"=|\+\+|--|\bfor\s*\(", body))


def _callbacks(ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]) -> tuple[int, ...]:
    from server.code.app.search.function_question import named_function

    root = ranked[0]
    if not _production(root) or root.symbol.count("::") != 1 or len(root.body) > _MAX_BODY:
        return ()
    names = set(_ITEM.findall(root.body))
    if len(names) != 1 or named_function([u.symbol for u in ranked[:_FIRST_PAGE]], query) != 0:
        return ()
    helper = names.pop()
    # The caller can supply a function and then ask about its bound form.
    # Reject an independent call or another symbol on the page.
    target = bare_name(root.symbol)
    supplied = set(re.findall(r"\b(?:callback|function|method)\s+(\w+)\b", query))
    spelled, _ = spelled_names(query, 8)
    if len(spelled) >= 8:
        return ()
    for parts in spelled:
        if parts == (target,) or parts in (("JavaScript",), ("TypeScript",)):
            continue
        if len(parts) != 1 or parts[0] not in supplied:
            return ()
        if any(bare_name(unnumbered(u.symbol)) == parts[0] for u in ranked):
            return ()
    # Numbered declarations still bind the same local name, and a later
    # declaration can replace the first one.
    if any(u.path == root.path and unnumbered(u.symbol) == root.symbol for u in ranked[1:]):
        return ()
    matches = [
        i
        for i, u in enumerate(ranked)
        if u.path == root.path and bare_name(unnumbered(u.symbol)) == helper
    ]
    if len(matches) != 1 or not matches[0]:
        return ()
    unit = ranked[matches[0]]
    if (
        not _production(unit)
        or unit.symbol != root.symbol.rpartition("::")[0] + "::" + helper
        or not (unit.end_line < root.start_line or unit.start_line > root.end_line)
        or _may_replace(unit, target)
        or any(
            u.path == root.path and u is not unit and _may_replace(u, target, helper)
            for u in [*ranked[1:], *duplicates]
        )
    ):
        return ()
    return (0, matches[0])


def _local_calls(ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]) -> tuple[int, ...]:
    """Shortlist local calls in one named function before starting the parser."""
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import (
        asks_for_behavior_source,
        group_subject,
        named_function,
    )

    root = ranked[0]
    if not _production(root) or root.symbol.count("::") != 1 or len(root.body) > _MAX_BODY:
        return ()
    target = bare_name(root.symbol)
    # Constructors can supply arguments to several invocations of the same function.
    prose = re.sub(r"(?<=[(,])\s*new\s+\w+\s*\(", "(", query)
    if (
        not target.isidentifier()
        or called_names(prose) != {target}
        or re.search(rf"(?:[.$:#]|->|\bnew\s)\s*{target}\s*\(", query)
        or named_function([u.symbol for u in ranked[:_FIRST_PAGE]], query) != 0
        or not asks_for_behavior_source(query)
        or not group_subject(query, ranked[:_FIRST_PAGE], (root.unit_id,))
        or any(u.namespace for u in duplicates)
    ):
        return ()
    code = _code(root)
    if not re.search(r"(?:\breturn\s+|=>\s*)\w+\s*\(", code):
        return ()
    pool = [*ranked[1:], *duplicates]
    if any(bare_name(unnumbered(u.symbol)) == target and _production(u) for u in pool):
        return ()
    module = root.symbol.partition("::")[0]
    siblings = [u for u in pool if u.path == root.path]
    if any(_may_replace(u, target) for u in siblings):
        return ()
    names = called_names(code)
    selected = [0]
    for i, unit in enumerate(ranked[1:], 1):
        name = bare_name(unnumbered(unit.symbol))
        if unit.path != root.path or name not in names:
            continue
        if (
            unit.symbol != f"{module}::{name}"
            or unit.via != "both"
            or not _production(unit)
            or any(
                not (unit.end_line < ranked[j].start_line or unit.start_line > ranked[j].end_line)
                for j in selected
            )
            or any(u is not unit and bare_name(unnumbered(u.symbol)) == name for u in siblings)
        ):
            return ()
        selected.append(i)
        if len(selected) > _MAX_READS:
            return ()
    return tuple(selected) if len(selected) > 1 else ()


def _returns(
    st: _SearchState, ranked: list[CodeUnit], candidates: tuple[int, ...]
) -> tuple[int, ...]:
    deadline = st.result.budget
    if not (caller := _parse(ranked[0], deadline, entry=True)):
        return ()
    # arguments() excludes shadowed names and calls inside nested functions.
    calls = {
        i: [arg.parent for arg in caller.arguments(bare_name(ranked[i].symbol))]
        for i in candidates[1:]
    }
    direct: set[int] = set()
    conditions = set()
    for i, sites in calls.items():
        for node in sites:
            if node != caller.body and node.parent.type != "return_statement":
                continue
            direct.add(i)
            while node != caller.body:
                node = node.parent
                if node.type == "if_statement":
                    conditions.add(node.child_by_field_name("condition"))
    if not direct or len(direct) >= _FIRST_PAGE:
        return ()
    # The direct results come first on short pages. Include predicates only
    # when the branch they control returns one of those results.
    guards = [
        i
        for i, sites in calls.items()
        if i not in direct
        and any(
            condition.start_byte <= call.start_byte < condition.end_byte
            for call in sites
            for condition in conditions
        )
    ]
    selected = (0, *sorted(direct), *guards)[:_FIRST_PAGE]
    return selected if all(_parse(ranked[i], deadline) for i in selected[1:]) else ()


def interface_call(ranked: list[CodeUnit], query: str) -> tuple[str, str] | None:
    """A single call matching the leading interface and a name in the next hit."""
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search.function_question import asks_for_wrapper

    call = _CALL.search(query)
    if not call or not call[1] or query.count("(") != 1 or query.count(")") != 1:
        return None
    owner, name = call[1], call[2]
    outline, impl = ranked[:2]
    if (
        outline.kind != "class_skeleton"
        or _noise_path(outline.path, prose=True)
        or bare_name(outline.symbol) != owner[0].upper() + owner[1:]
        or not re.search(rf"\b{re.escape(name)}\s*\(", _code(outline))
        or not _production(impl)
        or is_generated_file(impl.path)
        or impl.symbol.count("::") != 1
        or impl.via != "both"
        or name not in impl.body
        or len(impl.body) > _MAX_BODY
        or any(p not in ((owner, name), (name,)) for p in spelled_names(query, 8)[0])
        or asks_for_named_callers(query, name)
        or asks_for_wrapper(query, name)
    ):
        return None
    return owner, name


def _nested(
    ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[str, str] | None:
    if not (request := interface_call(ranked, query)):
        return None
    owner, name = request
    impl = ranked[1]
    # Another factory can expose an arrow, object method or property under
    # the same name. Its spelling alone makes the receiver uncertain.
    spelling = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    for unit in [*ranked[2:], *duplicates]:
        if unit.path == impl.path and unnumbered(unit.symbol) == impl.symbol:
            if unit.symbol != impl.symbol or unit.kind != "function":
                return None
            # The parser checks all chunks of the selected factory together.
            continue
        if (
            bare_name(unnumbered(unit.symbol)) == name
            or (name in unit.body and spelling.search(unit.body))
            or (owner in unit.body and _may_replace(unit, owner))
        ) and _production_path(unit.path):
            return None
    return owner, name


async def select_factory(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: list[CodeUnit]
) -> tuple[int, ...]:
    """Only parse an unambiguous candidate already retrieved for a behavior question."""
    from server.code.app.search import function_question as question

    if (
        len(ranked) + len(duplicates) > _MAX_UNITS
        or len(query) > 2048
        or not query.endswith("?")
        or "~~~" in query
        or "```" in query
        or is_generated_file(ranked[0].path)
        or not (asks_about_behavior(query) or question._RESULT_QUESTION.search(query))
        or not question._implementation_request(query)
    ):
        return ()
    if not st.definition_rows and "(" not in query:
        fields = option_fields(ranked[0], query)
        if not fields:
            return ()
        return await _checked(
            st,
            lambda: select_options(ranked, duplicates, fields, query, st.result.budget),
            "script options",
        )
    if _LOOKUP.search(query):
        return ()
    selected: tuple[int, ...] = ()
    method = None
    if st.definition_rows:
        if str(st.definition_rows[0]["chunk_id"]) != ranked[0].unit_id:
            return ()
        selected = _callbacks(ranked, query, duplicates)
        if not selected and "called_helpers_ms" not in st.work:
            candidates = _local_calls(ranked, query, duplicates)
            if not candidates:
                return ()
            return await _checked(st, lambda: _returns(st, ranked, candidates), "script return")
        # A pair can supply the answer only if both functions are served whole.
        if any(
            u.path == ranked[i].path and unnumbered(u.symbol) == ranked[i].symbol
            for i in selected
            for u in duplicates
        ):
            return ()
    elif method := _nested(ranked, query, duplicates):
        selected = (1,)
    if not selected or not question.group_subject(
        query, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)
    ):
        return ()
    deadline = st.result.budget

    def verify() -> bool:
        # A worker can start after the request stopped waiting for it.
        if deadline and not deadline.left_ms():
            return False
        unit = ranked[selected[0]]
        factory = _function(unit, duplicates)
        if not factory or (deadline and not deadline.left_ms()):
            return False
        if method:
            return bool(interface_members(ranked[0], method[1])) and _method(factory, unit, *method)
        helper = ranked[selected[1]]
        if not _populates(factory, bare_name(helper.symbol)) or deadline and not deadline.left_ms():
            return False
        fn = _function(helper, duplicates)
        return bool(
            fn
            and len(fn.steps) == 1
            and (value := fn.result())
            and value.type in {"function_expression", "arrow_function", "function"}
        )

    return await _checked(st, lambda: selected if verify() else (), "script factory")


async def _checked[T: tuple[Any, ...]](
    st: _SearchState, select: Callable[[], T], stage: str
) -> T | tuple[()]:
    deadline = st.result.budget
    if deadline and not deadline.left_ms():
        deadline.drop(stage)
        return ()
    try:
        async with asyncio.timeout(deadline.left_ms() / 1000 if deadline else None):
            verified = await asyncio.to_thread(select)
    except TimeoutError:
        if deadline:
            deadline.drop(stage)
        degradations.partial("code_index", "script_factory_unread")
        return ()
    if deadline and not deadline.left_ms():
        deadline.drop(stage)
        return ()
    return verified

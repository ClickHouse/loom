"""Show a requested nested function beside its public interface on a short page."""

from __future__ import annotations

import re
from typing import Any

from server.code.app.search.script_evidence import (
    _LOOKUP,
    _MAX_UNITS,
    _children,
    _only,
    _production_path,
)
from server.code.app.search.script_factories import (
    _checked,
    _Function,
    factory_declaration,
    interface_call,
    interface_members,
    nested_declaration,
)
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, estimate_unit_tokens, whole_for_card


def _returns_type(node: Any, name: str) -> bool:
    annotation = node.child_by_field_name("return_type")
    if not annotation or not (result := _only(annotation)):
        return False
    if result.type == "intersection_type":
        result = _children(result)[0]
    if result.type == "generic_type":
        result = result.child_by_field_name("name")
    return bool(result and result.type == "type_identifier" and result.text == name.encode())


def _decorated(factory: _Function, decl: Any, label: Any) -> bool:
    """Only accept an alternative return that hands this factory to an optional wrapper."""
    sites = factory.calls._occurrences(label.text)
    if sites == [label]:
        return not factory.other_returns([])
    if not sites or len(sites) != 2 or sites[0] != label:
        return False
    args = sites[1].parent
    if args.type != "arguments" or _only(args) != sites[1]:
        return False
    call = args.parent
    wrap = call.child_by_field_name("function")
    if not wrap or wrap.type != "identifier" or call.parent.type != "call_expression":
        return False
    ret = call.parent.parent
    if ret.type != "return_statement" or factory.other_returns([ret]):
        return False
    branch = ret.parent.parent if ret.parent.type == "statement_block" else ret.parent
    if branch.type != "if_statement" or branch not in factory.steps:
        return False
    condition = branch.child_by_field_name("condition")
    return bool(
        condition
        and re.fullmatch(
            rb"""\(\s*typeof\s+""" + re.escape(wrap.text) + rb"""\s*!==\s*['"]undefined['"]\s*\)""",
            condition.text,
        )
        and any(
            p.type == "optional_parameter"
            and (arg := p.child_by_field_name("pattern"))
            and arg.text == wrap.text
            for p in _children(decl.child_by_field_name("parameters"))
        )
    )


def _siblings(factory: _Function, prop: Any, members: list[Any]) -> bool:
    # An unknown computed key after the shorthand could replace it. A
    # symbol method can have a separate key and value in the object.
    for member in _children(prop.parent):
        if member.start_byte <= prop.start_byte or member.type == "shorthand_property_identifier":
            continue
        key = member.child_by_field_name("key") or member.child_by_field_name("name")
        if key and key.type == "property_identifier" and key.text != prop.text:
            continue
        if (
            not key
            or key.type != "computed_property_name"
            or not (symbol := _only(key))
            or symbol.type != "identifier"
            or not (uses := factory.calls._occurrences(symbol.text))
            or any(site.parent.type != "computed_property_name" for site in uses)
            or not (value := member.child_by_field_name("value"))
            or value.type != "identifier"
            or not any(
                m.type == "method_signature"
                and (k := m.child_by_field_name("name"))
                and k.text == b"[Symbol." + value.text + b"]"
                for m in members
            )
        ):
            return False
    return True


def _member(
    unit: CodeUnit, parts: list[CodeUnit], owner: str, name: str, members: list[Any]
) -> tuple[int, int, bytes] | None:
    chunks = [unit, *(p for p in parts if p.path == unit.path and p.symbol == unit.symbol)]
    chunks.sort(key=lambda u: u.start_line)
    if any(a.end_line + 1 != b.start_line for a, b in zip(chunks, chunks[1:], strict=False)):
        return None
    parsed = factory_declaration(unit, parts)
    if not parsed:
        return None
    decl, calls, first = parsed
    if (
        decl.type != "function_declaration"
        or not (label := decl.child_by_field_name("name"))
        or label.text != bare_name(unit.symbol).encode()
        or not _returns_type(decl, owner[0].upper() + owner[1:])
    ):
        return None
    factory = _Function(_children(decl.child_by_field_name("body")), calls, first)
    declaration = nested_declaration(factory, unit, owner, name)
    if not declaration or not _decorated(factory, decl, label):
        return None
    fn, prop = declaration
    if not _siblings(factory, prop, members):
        return None
    return first + fn.start_point[0], first + fn.end_point[0], fn.text


def _excerpt(
    outline: CodeUnit, unit: CodeUnit, parts: list[CodeUnit], owner: str, name: str
) -> tuple[CodeUnit, CodeUnit] | None:
    if not (members := interface_members(outline, name)):
        return None
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    span = _member(unit, parts, owner, name, members)
    if not span or not lines:
        return None
    # Only a leading comment outside the interface's indexed span can give
    # up room. Keep all of its members and their individual documentation.
    extra = len(outline.body.removesuffix("\n").split("\n")) - (
        outline.end_line - outline.start_line + 1
    )
    if extra < 0:
        return None
    body = outline.body.split("\n", extra)[-1]
    prefix = outline.body.removesuffix(body).strip()
    if (
        not re.match(r"\s*(?:export\s+)?interface\b", body)
        or prefix
        and (
            not prefix.startswith("/**")
            or not prefix.endswith("*/")
            or prefix.count("*/") != 1
            or name in prefix
        )
    ):
        return None
    method = "".join(lines[span[0] - unit.start_line : span[1] - unit.start_line + 1])
    if method.strip().encode() != span[2]:
        return None
    return outline.model_copy(update={"body": body}), unit.model_copy(
        update={
            "body": method,
            "start_line": span[0],
            "end_line": span[1],
            "signature": "",
            "description": "",
            "granularity": "window",
        }
    )


async def fit_declaration(
    st: _SearchState, ranked: list[CodeUnit], question: str, budget: int
) -> tuple[list[CodeUnit], int] | None:
    """Add source to an existing hit without choosing a different runtime implementation."""
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject
    from server.code.app.search.related_methods import _eligible

    page = st.result.units
    query = " ".join(question.split())
    parts = st.script_parts
    if (
        parts is None
        or not 2 <= len(page) <= _FIRST_PAGE
        or not page[0].body
        or not page[1].elided
        or not page[0].path.endswith((".ts", ".tsx"))
        or page[0].kind != "class_skeleton"
        or not page[1].path.endswith((".ts", ".tsx"))
        or len(ranked) + len(parts) > _MAX_UNITS
        or len(query) > 2048
        or st.definition_rows
        or "called_helpers_ms" in st.work
        or not _eligible(st, ranked, query)
        or any(u.namespace for u in parts)
        or not query.endswith("?")
        or _LOOKUP.search(query)
        or not asks_for_behavior_source(query)
        or not (request := interface_call(ranked, query))
        or not group_subject(query, page, (page[1].unit_id,))
        or not whole_for_card(page[1], ranked[1])
    ):
        return None
    unit = ranked[1]
    _, name = request
    for u in [*ranked[2:], *parts]:
        if u.path == unit.path and unnumbered(u.symbol) == unit.symbol:
            if u.symbol != unit.symbol or u.kind != "function":
                return None
            continue
        if u.kind in ("function", "class_skeleton") and name in u.body and _production_path(u.path):
            return None
    candidates: list[CodeUnit] = []

    def check() -> tuple[int, ...]:
        pair = _excerpt(page[0], unit, parts, *request)
        if not pair:
            return ()
        candidates.extend(pair)
        return (1,)

    if not await _checked(st, check, "script declaration"):
        return None
    api, member = candidates
    member.next = page[1].next
    shown = [page[0], member, *page[2:]]
    cost = sum(map(estimate_unit_tokens, shown))
    if cost > budget:
        cost += estimate_unit_tokens(api) - estimate_unit_tokens(shown[0])
        shown[0] = api
    return (shown, cost) if cost <= budget else None

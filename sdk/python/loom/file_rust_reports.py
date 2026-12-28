"""Corroborate a reported behavior in a Rust library's root source."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_behaviors import _observation
from loom.file_intent import sentences, simple_report
from loom.file_rust import _steps
from loom.file_selection import _requested_count
from loom.file_stage_links import (
    _BUDGET,
    _LIB,
    _available,
    _conditional,
    _items,
    _parser,
    _text,
    _verified,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_SCOPE = re.compile(
    r"\b(?:files?|paths?|(?:sub)?mod(?:ule)?s?|crates?|packages?|(?:sub)?(?:folders?|dirs?|director(?:y|ies))|"
    r"under|within|inside|outside|below|beneath|underneath|above|over|at|near|in|from|tests?|examples?)\b",
    re.I,
)
_EXTRA = re.compile(
    r"\b(?:and|or|then|plus|both|two|all|more|another|other|second|also|together|alongside|"
    r"trace|list|find|show|locate|including|explain|separate|different|instead|"
    r"functions|methods?|but|yet|so|while|whereas|along|as|via|using|through)\b|,",
    re.I,
)


class Site(NamedTuple):
    declaration: _Declaration
    body: _Words
    calls: _Words


class Report(NamedTuple):
    observation: str
    question: str
    facts: _Words
    action: bytes
    function: _Declaration

    def supports(self, sites: tuple[Site, ...]) -> bool:
        return any(
            site.declaration is self.function
            and self.action in site.calls
            and len(site.body & self.facts) >= 2
            for site in sites
        )


def _library(catalog: FileCatalog) -> bool:
    # Only parse the library root. Sibling files still compete in the ranking.
    files = catalog._modules
    return (
        2 <= len(files) <= 32
        and all(m.path.endswith(".rs") and m.path != "src/lib/mod.rs" for m in files)
        and any(
            m.path == _LIB and m.size_bytes is not None and 0 < m.size_bytes <= _BUDGET
            for m in files
        )
    )


def request(catalog: FileCatalog, query: str, terms: _Terms) -> Report | None:
    if not _library(catalog) or not (parts := _observation(query, terms)):
        return None
    pieces = sentences(query)
    if (
        len(pieces) != 2
        or not simple_report(pieces[0].text)
        or _SCOPE.search(query)
        or _EXTRA.search(pieces[1].text)
        or "  " in query
        or _requested_count(query)
    ):
        return None
    report, ask, _ = parts
    facts = report - ask
    # Only the leading action can bind the function. Matching a later noun
    # such as a parcel in a request to redirect a parcel is insufficient.
    action = next(terms(pieces[1].action))
    if len(facts) < 2 or action in report:
        return None
    function = None
    for name, rows in catalog._owners.items():
        if action not in terms(name):
            continue
        for row in rows:
            if row.kind != "function":
                continue
            if (
                function is not None
                or len(rows) != 1
                or row.path != _LIB
                or row.tier != "treesitter"
                or not 0 < row.start <= row.end
                or not re.fullmatch(
                    r"crate::(?:[A-Za-z_]\w*::)?" + re.escape(row.name), row.qualified
                )
            ):
                return None
            function = row
    if function is None or _parser() is None:
        return None
    return Report(pieces[0].text, pieces[1].action, facts, action, function)


# Code generation or a conditional build may remove the declaration.
_INERT = ("#[inline]", "#[inline(always)]", "#[inline(never)]", "#[cold]", "#[doc(hidden)]")


def _functions(root: Node) -> Iterator[tuple[str, Node]]:
    for item in _items(root, trusted=_INERT):
        if item.type == "function_item":
            yield "crate::", item
        if (
            item.type != "mod_item"
            or not (body := item.child_by_field_name("body"))
            or _conditional(body)
        ):
            continue
        owner = _text(item.child_by_field_name("name"))
        if not owner.isidentifier() or owner in {"test", "tests"}:
            continue
        for child in _items(body, trusted=_INERT):
            if child.type == "function_item":
                yield "crate::" + owner + "::", child


def _expression(statement: Node, terms: _Terms) -> tuple[_Words, _Words] | None:
    words: set[bytes] = set()
    calls: set[bytes] = set()
    if statement.type == "return_expression":
        values = _steps(statement)
        if len(values) != 1:
            return None
        statement = values[0]
    pending = [statement]
    while pending:
        part = pending.pop()
        if part.is_extra or part.type.endswith("_literal"):
            continue
        # Limit evidence to straight-line calls and their operands.
        # A nested return, for example, can prevent a call from running.
        if part.type not in (
            "call_expression",
            "arguments",
            "identifier",
            "field_identifier",
            "scoped_identifier",
            "field_expression",
            "parenthesized_expression",
            "reference_expression",
            "self",
            "crate",
            "super",
        ):
            return None
        if part.type == "call_expression" and (target := part.child_by_field_name("function")):
            if target.type == "scoped_identifier":
                target = target.child_by_field_name("name")
            elif target.type == "field_expression":
                target = target.child_by_field_name("field")
            if target and target.type in ("identifier", "field_identifier"):
                calls.update(terms(_text(target)))
        if part.type in ("identifier", "field_identifier"):
            words.update(terms(_text(part)))
        else:
            pending.extend(part.named_children)
    return frozenset(words), frozenset(calls)


def _arm(step: Node, field: str) -> Node | None:
    arm = step.child_by_field_name(field)
    if arm and arm.type == "else_clause":
        arm = arm.named_children[-1]
    if not arm or arm.type != "block":
        return None
    steps = _steps(arm)
    return steps[0] if len(steps) == 1 else None


def _guard(condition: Node) -> tuple[Node, str, str] | None:
    """Keep a simple pattern binding separate from the input it tests."""
    value = condition
    binding = ""
    if condition.type == "let_condition":
        pattern = condition.child_by_field_name("pattern")
        if not pattern or pattern.type != "tuple_struct_pattern":
            return None
        parts = _steps(pattern)
        if (
            len(parts) != 2
            or _text(parts[0]) not in {"Some", "Ok", "Err"}
            or parts[1].type != "identifier"
            or not re.fullmatch(r"[a-z_]\w*", _text(parts[1]))
        ):
            return None
        binding = _text(parts[1])
        if not (tested := condition.child_by_field_name("value")):
            return None
        value = tested
    field = value
    if value.type == "call_expression":
        if _steps(value.child_by_field_name("arguments")) or not (
            method := value.child_by_field_name("function")
        ):
            return None
        field = method
    if field.type != "field_expression" or not (source := field.child_by_field_name("value")):
        return None
    if source.type not in ("identifier", "self"):
        return None
    return value, binding, _text(source)


def _unary_call(node: Node | None) -> tuple[str, Node] | None:
    if not node or node.type != "call_expression":
        return None
    target = node.child_by_field_name("function")
    if not target or target.type not in ("identifier", "scoped_identifier"):
        return None
    args = _steps(node.child_by_field_name("arguments"))
    return (_text(target), args[0]) if len(args) == 1 else None


def _converted(direct: Node | None, fallback: Node, binding: str, source: str) -> bool:
    """The same call can take a value directly or a conversion of the same input."""
    left, right = _unary_call(direct), _unary_call(fallback)
    return bool(
        left
        and right
        and left[0] == right[0]
        and left[1].type == "identifier"
        and _text(left[1]) == binding
        and (conversion := _unary_call(right[1]))
        and _text(conversion[1]) == source
    )


def _statements(step: Node, terms: _Terms) -> Iterator[tuple[_Words, _Words]]:
    if step.type != "if_expression":
        if evidence := _expression(step, terms):
            yield evidence
        return
    if not (condition := step.child_by_field_name("condition")):
        return
    if not (tested := _guard(condition)):
        return
    value, binding, source = tested
    if not (guard := _expression(value, terms)):
        return
    direct = _arm(step, "consequence")
    if direct and (evidence := _expression(direct, terms)):
        yield guard[0] | evidence[0], evidence[1]
    fallback = _arm(step, "alternative")
    if fallback and (evidence := _expression(fallback, terms)):
        facts = guard[0] | evidence[0]
        if binding and _converted(direct, fallback, binding, source):
            facts |= frozenset(terms(binding))
        yield facts, evidence[1]


def library_root(catalog: FileCatalog, sources: Mapping[str, str]) -> Node | None:
    # A file can provide local evidence even when imports prevent call tracing.
    if not _library(catalog) or not (parser := _parser()):
        return None
    return parser.parse(sources[_LIB].encode()).root_node


def sites(catalog: FileCatalog, root: Node | None, terms: _Terms) -> tuple[Site, ...]:
    if not root or not _available(root):
        return ()
    found = []
    for scope, fn in _functions(root):
        name = _text(fn.child_by_field_name("name"))
        rows = catalog._owners.get(name, ())
        if len(rows) != 1 or rows[0].qualified != scope + name or not _verified(fn, rows[0], _LIB):
            continue
        # Restrict this check to one statement. An earlier branch can
        # leave a later call unreachable.
        steps = _steps(fn.child_by_field_name("body"))
        if len(steps) != 1:
            continue
        for words, calls in _statements(steps[0], terms):
            if calls and len(words) >= 3:
                found.append(Site(rows[0], words, calls))
    return tuple(found)

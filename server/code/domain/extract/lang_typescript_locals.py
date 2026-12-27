"""Lexical lookup for nested JavaScript and TypeScript functions."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from typing import Any

from server.code.domain.extract.lang_typescript_nodes import _comment_above, _signature, _unwrap
from server.code.domain.extract.treesitter import Symbol, node_text

_DECLARATIONS = {"function_declaration", "generator_function_declaration"}
# Bound repeated scope prefixes even in generated files with deeply nested bodies.
_MAX_LOCAL_DEPTH = 16


def _returned_methods(statement: Any) -> Iterator[Any]:
    """Keep the method in the address of a helper inside a returned object."""
    value = next((n for n in statement.named_children if n.type != "comment"), None)
    obj = _unwrap(value)
    if obj is None or obj.type != "object":
        return
    for member in obj.named_children:
        if member.type == "method_definition":
            name = member.child_by_field_name("name")
            if name is not None and name.type == "property_identifier":
                yield member


def _children(node: Any, source: bytes) -> Iterator[tuple[str, Any]]:
    body = node.child_by_field_name("body")
    if body is None or node.has_error:
        return
    for child in body.named_children:
        if child.type in _DECLARATIONS:
            name = child.child_by_field_name("name")
            if name is not None:
                yield node_text(name, source), child
        elif child.type == "return_statement":
            for method in _returned_methods(child):
                yield node_text(method.child_by_field_name("name"), source), method


def local_functions(
    roots: list[tuple[str, Any]], symbols: list[Symbol], source: bytes, path: str
) -> Iterator[Symbol]:
    """A scoped key keeps private functions out of bare call and import resolution.

    Leave calls and chunks with their existing top-level owners. An explicit
    lookup reads the local span from the same source without embedding it twice.
    """
    if not roots:
        return
    taken = Counter(s.qualified_name for s in symbols)
    pending = [(q, n, 0) for q, n in roots if taken[q] == 1]
    while pending:
        parent, node, depth = pending.pop()
        if depth >= _MAX_LOCAL_DEPTH:
            continue
        children = list(_children(node, source))
        counts = Counter(name for name, _ in children)
        for name, child in children:
            qualified = f"{parent}::{name}"
            if not name or counts[name] != 1 or qualified in taken:
                continue
            pending.append((qualified, child, depth + 1))
            if child.type in _DECLARATIONS:
                yield Symbol(
                    qualified_name=qualified,
                    name="::".join(qualified.rsplit("::", 2)[-2:]),
                    kind="local_function",
                    signature=_signature(child, source),
                    path=path,
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    doc_comment=_comment_above(child, source),
                )

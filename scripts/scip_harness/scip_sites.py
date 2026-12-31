"""Match compiler occurrences to syntax in one source file."""

from __future__ import annotations

import importlib
import re
from array import array
from functools import cache
from typing import Any

from tree_sitter import Language, Node, Parser, Query, QueryCursor

_MAX_BYTES = 4 * 1024 * 1024
_FUNCTIONS = {
    "function_definition",
    "function_declaration",
    "method_declaration",
    "method_definition",
    "constructor_declaration",
    "arrow_function",
    "function_expression",
    "generator_function_declaration",
    "generator_function",
}
_BARRIERS = {
    "ERROR",
    "lambda",
    "lambda_expression",
    "lambda_literal",
    "func_literal",
    "anonymous_function",
    "class_body",
    "class_definition",
    "template_body",
    "decorator",
    "annotation",
}
_NAMES = {
    "identifier",
    "field_identifier",
    "property_identifier",
    "type_identifier",
    "private_property_identifier",
}
_MEMBER_FIELDS = {
    "attribute": "attribute",
    "member_expression": "property",
    "selector_expression": "field",
    "field_expression": "field",
    "qualified_type": "name",
    "generic_function": "function",
}
_Span = tuple[int, int]
_Owner = tuple[str, str]


@cache
def _grammar(language: str) -> Language:
    module, method = "tree_sitter_" + language, "language"
    if language in {"typescript", "tsx"}:
        module, method = "tree_sitter_typescript", "language_" + language
    try:
        return Language(getattr(importlib.import_module(module), method)())
    except ImportError as exc:
        raise SystemExit(f"SCIP conversion needs pip install {module.replace('_', '-')}") from exc


@cache
def _scala_closure_query() -> Query:
    return Query(
        _grammar("scala"),
        "(wildcard) @placeholder [(case_block) (indented_cases)] @cases",
    )


def _scala_closures(root: Node) -> set[int]:
    """Scala parses partial and placeholder functions without a lambda node."""
    nodes = QueryCursor(_scala_closure_query()).captures(root)
    closures = {
        block.id
        for block in nodes.get("cases", [])
        if block.parent and block.parent.type not in {"match_expression", "catch_clause"}
    }
    for wildcard in nodes.get("placeholder", []):
        parent = wildcard.parent
        while parent and parent.type in {"ascription_expression", "parenthesized_expression"}:
            parent = parent.parent
        # A bare argument binds the call itself. In map(target(_)) the next
        # argument list belongs to map, which still executes in the outer body.
        if parent and parent.type == "arguments":
            parent = parent.parent
        while parent and parent.type in {
            "call_expression",
            "generic_function",
            "field_expression",
            "infix_expression",
            "prefix_expression",
        }:
            if parent.id in closures:
                break
            closures.add(parent.id)
            parent = parent.parent
    return closures


def _callable(node: Node, bounds: _Span | None) -> Node | None:
    """Map a definition token to its callable, including a variable bound to an arrow."""
    parent = node.parent
    if parent is None or parent.child_by_field_name("name") != node:
        return None
    if parent.type in _FUNCTIONS:
        return parent
    if parent.type not in {"variable_declarator", "public_field_definition", "field_definition"}:
        return None
    value = parent.child_by_field_name("value")
    # The name of a wrapper cannot prove that a callback implements the binding.
    if value is not None and value.type == "call_expression":
        args = value.child_by_field_name("arguments")
        value = args.named_child(0) if args else None
        if value is None or value.byte_range != bounds:
            return None
    return value if value is not None and value.type in _FUNCTIONS else None


def _call(node: Node, language: str) -> Node | None:
    """Walk only the callee's name. Receivers and arguments cannot name this call."""
    while (parent := node.parent) is not None:
        kind = parent.type
        if parent.has_error:
            return None
        if kind in {"call", "call_expression"}:
            callee = (
                parent.named_child(0)
                if language == "kotlin"
                else parent.child_by_field_name("function")
            )
            return parent if callee == node else None
        if kind == "method_invocation":
            return parent if parent.child_by_field_name("name") == node else None
        if kind == "instance_expression":
            return parent if parent.named_child(0) == node else None
        if kind in {"new_expression", "object_creation_expression", "type_conversion_expression"}:
            # Go parses some generic calls as conversions. Only a compiler
            # function binding reaches this check, never the converted type.
            field = "constructor" if kind == "new_expression" else "type"
            return parent if parent.child_by_field_name(field) == node else None
        if kind in _MEMBER_FIELDS:
            if parent.child_by_field_name(_MEMBER_FIELDS[kind]) != node:
                return None
        elif kind in {"navigation_expression", "scoped_type_identifier", "stable_type_identifier"}:
            if parent.named_child(parent.named_child_count - 1) != node:
                return None
        elif kind in {"generic_type", "instantiation_expression", "parenthesized_type"}:
            if parent.named_child(0) != node:
                return None
        elif kind == "index_expression" and language == "go":
            # Go parses a generic function's single type argument like an index.
            if parent.child_by_field_name("operand") != node:
                return None
        elif kind not in {"parenthesized_expression", "non_null_expression"}:
            return None
        node = parent
    return None


class Sites:
    """One parse and one map from syntax declarations to compiler identities."""

    def __init__(self, lines: list[str], language: str, encoding: int) -> None:
        if sum(map(len, lines)) + len(lines) - 1 > _MAX_BYTES:
            raise ValueError("source exceeds the 4 MiB parser limit")
        source = "\n".join(lines).encode()
        if len(source) > _MAX_BYTES:
            raise ValueError("source exceeds the 4 MiB parser limit")
        self.language = language
        self.encoding = encoding
        self.lines = lines
        self.starts = array("I", [0])
        self.starts.extend(m.end() for m in re.finditer(b"\n", source))
        self.columns: dict[int, array[int]] = {}
        self.root = Parser(_grammar(language)).parse(source).root_node
        self.closures = _scala_closures(self.root) if language == "scala" else set()
        self.owners: dict[int, tuple[_Owner, _Span | None] | None] = {}

    def _offset(self, row: int, col: int) -> int | None:
        if not 0 <= row < len(self.lines) or col < 0:
            return None
        line = self.lines[row]
        if line.isascii():
            return self.starts[row] + col if col <= len(line) - line.endswith("\r") else None
        if self.encoding not in {1, 2, 3}:
            return None
        if row not in self.columns:
            offset = self.starts[row]
            mapping = array("i", [offset])
            for char in line.removesuffix("\r"):
                size = len(char.encode())
                # A continuation byte or the middle of a surrogate pair has no offset.
                if self.encoding == 1 and size > 1:
                    mapping.extend([-1] * (size - 1))
                elif self.encoding == 2 and ord(char) > 0xFFFF:
                    mapping.append(-1)
                offset += size
                mapping.append(offset)
            self.columns[row] = mapping
        columns = self.columns[row]
        return columns[col] if col < len(columns) and columns[col] >= 0 else None

    def span(self, rng: Any) -> _Span | None:
        if len(rng) not in {3, 4}:
            return None
        start = self._offset(rng[0], rng[1])
        end = self._offset(rng[0] if len(rng) == 3 else rng[2], rng[-1])
        if start is None or end is None or start >= end:
            return None
        return start, end

    def token(self, rng: Any) -> Node | None:
        span = self.span(rng)
        if span is None:
            return None
        node = self.root.descendant_for_byte_range(*span)
        if node is None or node.type not in _NAMES or node.byte_range != span:
            return None
        return node

    def define(self, occ: Any, owner: _Owner) -> None:
        token = self.token(occ.range)
        bounds = self.span(occ.enclosing_range)
        if token is None or (fn := _callable(token, bounds)) is None:
            return
        if occ.enclosing_range and bounds is None:
            return
        value = (owner, bounds)
        if self.owners.setdefault(fn.id, value) != value:
            self.owners[fn.id] = None

    def _owner(self, node: Node, *, type_ref: bool) -> _Owner | None:
        start, end = node.byte_range
        while (parent := node.parent) is not None:
            if parent.type in _BARRIERS or (self.closures and node.id in self.closures):
                return None
            if parent.type in _FUNCTIONS:
                if (
                    not type_ref
                    and node != parent.child_by_field_name("body")
                    and node.type != "function_body"
                ):
                    return None
                entry = self.owners.get(parent.id)
                if not entry:
                    return None
                owner, bounds = entry
                if bounds is not None and not (bounds[0] <= start and end <= bounds[1]):
                    return None
                return owner
            node = parent
        return None

    def reference(self, node: Node, *, type_ref: bool) -> tuple[_Owner, _Span | None] | None:
        if self.language in {"typescript", "tsx"}:
            # A type query may qualify its operand or split it across lines.
            part = node
            while part.parent and part.parent.type == "member_expression":
                part = part.parent
            if part.parent and part.parent.type == "type_query":
                type_ref = True
        if type_ref:
            owner = self._owner(node, type_ref=True)
            return (owner, None) if owner else None
        call = _call(node, self.language)
        if call is None:
            return None
        owner = self._owner(call, type_ref=False)
        return (owner, call.byte_range) if owner else None

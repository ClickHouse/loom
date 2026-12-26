"""Bind C++ reference positions to their enclosing definitions in the matching checkout."""

from __future__ import annotations

import tree_sitter_cpp
from tree_sitter import Language, Node, Parser

_CPP = Language(tree_sitter_cpp.language())
_MAX_BYTES = 4 * 1024 * 1024


class CppSites:
    def __init__(
        self, lines: list[str], encoding: int, definitions: list[tuple[int, int, str, str]]
    ) -> None:
        self.lines = lines
        # scip-clang emits byte offsets with position_encoding unspecified.
        self.encoding = encoding or 1
        self.columns: dict[int, dict[int, int]] = {}
        self.owners: dict[int, tuple[str, str] | None] = {}
        if sum(map(len, lines)) + max(0, len(lines) - 1) > _MAX_BYTES:
            raise ValueError("C++ source exceeds the 4 MiB parser limit")
        source = "\n".join(lines).encode()
        if len(source) > _MAX_BYTES:
            raise ValueError("C++ source exceeds the 4 MiB parser limit")
        self.root = Parser(_CPP).parse(source).root_node
        for line, col, name, signature in definitions:
            node, point = self._node(line, col)
            while node is not None and node.type not in {
                "function_definition",
                "lambda_expression",
                "ERROR",
            }:
                node = node.parent
            if node is None or node.type != "function_definition":
                continue
            # Definitions in a body (including local prototypes) do not name its owner.
            declarator = node.child_by_field_name("declarator")
            if declarator and declarator.start_point <= point < declarator.end_point:
                owner = (name, signature)
                self.owners[node.id] = owner if self.owners.get(node.id, owner) == owner else None

    def _point(self, line: int, col: int) -> tuple[int, int] | None:
        if not 1 <= line <= len(self.lines) or col < 0:
            return None
        text = self.lines[line - 1].removesuffix("\r")
        if text.isascii():
            return (line - 1, col) if col < len(text) else None
        if self.encoding == 1:
            raw = text.encode()
            if col >= len(raw) or (raw[col] & 0xC0) == 0x80:
                return None
            return (line - 1, col)
        if line not in self.columns:
            units = offset = 0
            mapping = {}
            for char in text:
                if self.encoding not in (2, 3) and not char.isascii():
                    break
                mapping[units] = offset
                size = len(char.encode())
                units += 2 if self.encoding == 2 and ord(char) > 0xFFFF else 1
                offset += size
            self.columns[line] = mapping
        byte = self.columns[line].get(col)
        return None if byte is None else (line - 1, byte)

    def _node(self, line: int, col: int) -> tuple[Node | None, tuple[int, int]]:
        point = self._point(line, col)
        if point is None:
            raise ValueError(f"C++ index position outside source at line {line}, column {col}")
        return self.root.descendant_for_point_range(point, (point[0], point[1] + 1)), point

    def factory_type(self, line: int, col: int) -> tuple[int, int] | None:
        """Return the compiler position of Inner in make_shared<Outer<T>::Inner<U>>."""
        node, _ = self._node(line, col)
        if not node:
            return None
        template = _factory(node)
        if template is None:
            return None
        argument = _first_argument(template)
        if argument is None:
            return None
        token = argument.child_by_field_name("type") or argument
        while True:
            # The grammar wraps both typename and the template keyword.
            if token.type in {"dependent_type", "dependent_name"}:
                name = next((n for n in token.named_children if n.type != "comment"), None)
            else:
                name = token.child_by_field_name("name")
            if name is None:
                break
            token = name
        row, byte = token.start_point
        if self.encoding == 1 or self.lines[row].isascii():
            return row + 1, byte
        prefix = self.lines[row].encode()[:byte].decode()
        if self.encoding == 2:
            return row + 1, len(prefix.encode("utf-16-le")) // 2
        if self.encoding == 3:
            return row + 1, len(prefix)
        return None

    def invocation_range(self, line: int, col: int) -> tuple[int, int] | None:
        """Return the byte range of an explicit call whose callee is at this position."""
        node, point = self._node(line, col)
        if (
            node is None
            or node.type not in {"identifier", "field_identifier"}
            or node.start_point != point
        ):
            return None
        # A receiver, a template argument or a namespace is not the called name.
        while node.parent is not None:
            parent = node.parent
            if parent.type == "call_expression":
                if parent.has_error or parent.child_by_field_name("function") != node:
                    return None
                return parent.start_byte, parent.end_byte
            if parent.type in {"qualified_identifier", "template_function", "template_method"}:
                if parent.child_by_field_name("name") != node:
                    return None
            elif parent.type == "field_expression":
                if parent.child_by_field_name("field") != node:
                    return None
            elif parent.type not in {"parenthesized_expression", "dependent_name"}:
                return None
            node = parent
        return None

    def caller(
        self, line: int, col: int, *, constructor: bool = False, factory: bool = False
    ) -> tuple[str, str] | None:
        node, _ = self._node(line, col)
        if node is None or node.is_missing:
            return None
        if factory:
            # Taking the address of a factory constructs nothing.
            node = _factory(node)
            if not node or not _constructs_object(node):
                return None
        elif not constructor and _function_value(node):
            return None
        while node.parent is not None:
            parent = node.parent
            if parent.type in {
                "ERROR",
                # A member initializer belongs to the local class.
                "field_declaration_list",
                # The operand names a function without invoking it.
                "decltype",
                "sizeof_expression",
                "alignof_expression",
                "noexcept",
                "requires_expression",
            }:
                return None
            # The grammar can parse noexcept as a call within an expression.
            if parent.type == "call_expression":
                called = parent.child_by_field_name("function")
                if called and called.type == "identifier" and called.text == b"noexcept":
                    return None
            if parent.type == "lambda_expression" and node != parent.child_by_field_name(
                "captures"
            ):
                return None
            if parent.type == "function_definition":
                if node == parent.child_by_field_name("body") or node.type in {
                    "field_initializer_list",
                    "try_statement",
                }:
                    return self.owners.get(parent.id)
                return None
            node = parent
        return None


def _outer_name(node: Node) -> Node:
    while node.parent and node.parent.type in {
        "dependent_name",
        "qualified_identifier",
        "field_expression",
        "parenthesized_expression",
        "template_function",
        "template_method",
    }:
        node = node.parent
    return node


def _factory(node: Node) -> Node | None:
    while node.parent and node.type not in {"call_expression", "function_definition"}:
        if node.type in {"template_type", "template_function", "template_method"}:
            return node
        node = node.parent
    return None


def _first_argument(node: Node) -> Node | None:
    arguments = node.child_by_field_name("arguments")
    if not arguments:
        return None
    return next((n for n in arguments.named_children if n.type != "comment"), None)


def _constructs_object(node: Node) -> bool:
    """Require a factory invocation or a construction tag used as an argument."""
    argument = _first_argument(node)
    if not argument:
        return False
    decl = argument.child_by_field_name("declarator")
    while decl:
        if decl.type in {
            "abstract_pointer_declarator",
            "abstract_reference_declarator",
            "abstract_function_declarator",
        }:
            return False
        decl = decl.child_by_field_name("declarator")
    name = node.child_by_field_name("name")
    tag = name is not None and name.text == b"in_place_type"
    outer = _outer_name(node)
    parent = outer.parent
    if parent is None:
        return False
    if node.type == "template_type":
        # A direct initializer with identifier arguments can parse as a declaration.
        if parent.type != "parameter_declaration":
            return False
        declarator = parent.child_by_field_name("declarator")
        return tag or (declarator is not None and declarator.type == "abstract_function_declarator")
    if tag:
        return parent.type in {"argument_list", "initializer_list"}
    return parent.type == "call_expression" and parent.child_by_field_name("function") == outer


def _function_value(node: Node) -> bool:
    """Recognize direct references to function values without losing implicit calls."""
    if node.parent and node.parent.type == "operator_name":
        node = node.parent
    if not node.is_named:
        # Operator overloads use the punctuation's source position.
        return False
    node = _outer_name(node)
    parent = node.parent
    if not parent:
        return False
    if parent.type == "assignment_expression":
        # A compiler hit on the operator itself calls its overload.
        return node == parent.child_by_field_name("right")
    if parent.type == "pointer_expression" and parent.children[0].type == "&":
        return True
    return parent.type in {
        "argument_list",
        "initializer_list",
        "lambda_capture_initializer",
        "conditional_expression",
        "binary_expression",
        "cast_expression",
        "expression_statement",
        "init_declarator",
        "return_statement",
    }

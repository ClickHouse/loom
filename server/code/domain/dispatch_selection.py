"""Local evidence for an indexed dispatch. Names here never create call edges."""

from __future__ import annotations

import keyword
import re
from typing import Any

from server.code.domain.declaration import Declarations
from server.code.domain.extract.lang_python import import_candidates
from server.code.domain.extract.py_member_reads import call_bindings


def _key(node: Any) -> bytes:
    if node is None or node.type != "string" or node.end_byte - node.start_byte > 130:
        return b""
    text: bytes = node.text
    # Escapes, interpolation and prefixes need language-specific evaluation.
    if text[:1] not in (b"'", b'"') or text[-1:] != text[:1] or text[1:2] == text[:1]:
        return b""
    value = text[1:-1]
    return value if b"\\" not in value and value.decode().isprintable() else b""


def _table(body: Any, operand: Any) -> Any:
    if body.named_child_count == 1 and operand.type == "dictionary":
        return operand
    if body.named_child_count != 2 or operand.type != "identifier":
        return None
    statement = body.named_children[0]
    if statement.type != "expression_statement" or statement.named_child_count != 1:
        return None
    assignment = statement.named_children[0]
    if assignment.type != "assignment" or assignment.named_child_count != 2:
        return None
    left = assignment.child_by_field_name("left")
    if left is None or left.type != "identifier" or left.text != operand.text:
        return None
    return assignment.child_by_field_name("right")


def selection(body: Any, call: Any, start: int) -> dict[str, Any]:
    """A single literal lookup in a one or two statement Python function."""
    statement = call.parent
    if (
        statement.type not in {"return_statement", "expression_statement"}
        or statement.named_child_count != 1
        or statement.parent != body
        or body.named_child_count > 2
        or body.named_children[-1] != statement
    ):
        return {}
    fn = call.child_by_field_name("function")
    # One operand, two brackets and one literal. A trailing comma selects a tuple.
    if fn is None or fn.type != "subscript" or fn.child_count != 4:
        return {}
    key = _key(fn.child_by_field_name("subscript"))
    operand = fn.child_by_field_name("value")
    if not key or operand is None:
        return {}
    table = _table(body, operand)
    if table is None or table.type != "dictionary" or table.named_child_count > 32:
        return {}
    parameters = body.parent.child_by_field_name("parameters")
    if parameters is None or parameters.named_child_count > 32:
        return {}
    if any(p.type != "identifier" for p in parameters.named_children):
        return {}
    local = {p.text for p in parameters.named_children}
    if operand.type == "identifier":
        if operand.text in local:
            return {}
        local.add(operand.text)
    names = {}
    for pair in table.named_children:
        if pair.type != "pair":
            return {}
        literal = _key(pair.child_by_field_name("key"))
        entry = pair.child_by_field_name("value")
        if (
            not literal
            or literal in names
            or entry is None
            or entry.type != "identifier"
            or entry.end_byte - entry.start_byte > 128
            or entry.text in local
        ):
            return {}
        name = entry.text.decode()
        if not name.isascii() or not name.isidentifier() or keyword.iskeyword(name):
            return {}
        names[literal] = {"name": name, "line": start + entry.start_point[0]}
    return {"selection": names[key]} if key in names else {}


def _module(path: str, source: bytes) -> list[Any]:
    parsed = Declarations.parse(path, source)
    if (
        not parsed
        or parsed.grammar != "python"
        or parsed.root.has_error
        or parsed.root.descendant_count > 2048
    ):
        return []
    # Direct declarations and imports only. An expression at module scope
    # can change bindings before a caller uses them.
    children = parsed.root.named_children
    if any(
        item.type
        not in {"function_definition", "import_statement", "import_from_statement", "comment"}
        and not (
            item.type == "expression_statement"
            and item.named_child_count == 1
            and item.named_children[0].type == "string"
        )
        for item in children
    ):
        return []
    return list(children)


def imported(
    path: str, source: bytes, owner: str, first: int, last: int, name: str
) -> tuple[int, str, list[str]] | None:
    """Locate the unshadowed import in the same module as the dispatch."""
    items = _module(path, source)
    if not items or path.count("/") > 6:
        return None
    bindings = call_bindings(path, source)
    origin = bindings.imports.get(name)
    if not origin or origin[1] != name or owner not in bindings.definitions:
        return None
    if not any(
        item.type == "function_definition"
        and item.start_point[0] + 1 == first
        and item.end_point[0] + 1 == last
        and item.child_by_field_name("name").text == owner.encode()
        for item in items
    ):
        return None
    # Only a direct, single, unaliased import supplies a location.
    module = origin[0]
    matches = [
        node
        for node in items
        if node.type == "import_from_statement"
        and node.text.split() == [b"from", module.encode(), b"import", name.encode()]
    ]
    if (
        len(matches) != 1
        or len(module) > 256
        or not re.fullmatch(r"\.*[A-Za-z_][\w.]*", module, re.ASCII)
    ):
        return None
    paths = import_candidates(path, module)
    if not 0 < len(paths) <= 64:
        return None
    return matches[0].start_point[0] + 1, module, paths


def definition_line(path: str, source: bytes, name: str) -> int:
    """Require one unshadowed top-level function in the included file."""
    items = _module(path, source)
    if items and name in call_bindings(path, source).definitions:
        for item in items:
            if (
                item.type == "function_definition"
                and item.child_by_field_name("name").text == name.encode()
            ):
                return int(item.start_point[0]) + 1
    return 0

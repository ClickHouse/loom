"""Local evidence for an indexed dispatch. Names here never create call edges."""

from __future__ import annotations

import keyword
from typing import Any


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

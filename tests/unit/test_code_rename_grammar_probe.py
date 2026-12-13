"""Every node type and field name the rename plan's Python rules read exists in the
loaded grammar, and the rules read none outside the lists: a grammar upgrade that
renames a node fails here instead of silently dropping sites."""

from __future__ import annotations

import ast
import inspect

import pytest

from server.code.domain.rename import py_scopes

tree_sitter = pytest.importorskip("tree_sitter")
tree_sitter_python = pytest.importorskip("tree_sitter_python")

LANGUAGE = tree_sitter.Language(tree_sitter_python.language())


def _strings(nodes: list[ast.expr]) -> set[str]:
    return {n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)}


def _literals_read(source: str) -> tuple[set[str], set[str]]:
    """(node types, field names) code spells: compared with a node's `.type`, directly or
    through a name bound to it, or a key of a dict literal looked up by one; or passed
    to `child_by_field_name`, `_is`, or `_field_role` (a rule that calls `_is` with it)."""
    tree = ast.parse(source)
    typed = {  # names bound to a node's type: `t = parent.type`
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign) and getattr(node.value, "attr", "") == "type"
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def is_type(node: ast.expr) -> bool:
        return getattr(node, "attr", "") == "type" or getattr(node, "id", "") in typed

    types: set[str] = set()
    fields: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Attribute(attr="child_by_field_name"), args=args):
                fields |= _strings(args)
            case ast.Call(func=ast.Name(id="_is"), args=[_, field, *_]):
                fields |= _strings([field])
            case ast.Call(func=ast.Name(id="_field_role"), args=[field, *_]):
                fields |= _strings([field])
            case ast.Compare(left=left, comparators=rights) if is_type(left):
                for right in rights:
                    types |= _strings(
                        right.elts if isinstance(right, ast.Tuple | ast.Set) else [right]
                    )
            case ast.Call(
                func=ast.Attribute(value=ast.Dict(keys=keys), attr="get"), args=[key, *_]
            ) if is_type(key):
                types |= _strings([k for k in keys if k is not None])
    return types, fields


def test_the_scan_reads_every_form_a_node_type_is_read_in() -> None:
    source = """
x = node.child_by_field_name("f1")
_is(parent, "f2", child)
_field_role("f3", "member")
if node.type == "a" or node.type in ("b", "c"): pass
t = parent.type
if t == "d" or t not in {"e"}: pass
{"g": 1}.get(t, 0)
{"h": 1}.get(node.type)
other == "no"
"""
    assert _literals_read(source) == (set("abcdegh"), {"f1", "f2", "f3"})


def test_every_listed_node_type_and_field_exists_in_the_python_grammar() -> None:
    missing = sorted(t for t in py_scopes.NODE_TYPES if LANGUAGE.id_for_node_kind(t, True) is None)
    assert missing == []
    assert sorted(t for t in py_scopes.TOKENS if LANGUAGE.id_for_node_kind(t, False) is None) == []
    assert sorted(f for f in py_scopes.FIELDS if LANGUAGE.field_id_for_name(f) is None) == []


def test_the_rules_read_only_listed_node_types_and_fields() -> None:
    types, fields = _literals_read(inspect.getsource(py_scopes))
    assert types and fields
    assert types - py_scopes.NODE_TYPES == set()
    assert fields - py_scopes.FIELDS == set()
    assert set(py_scopes._ROLE_RULES) <= py_scopes.NODE_TYPES

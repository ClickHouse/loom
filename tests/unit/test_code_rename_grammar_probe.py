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


def _literals_read() -> tuple[set[str], set[str]]:
    """(node types, field names) the module's code spells: compared with a `.type`, or
    passed to `child_by_field_name`."""
    types: set[str] = set()
    fields: set[str] = set()
    for node in ast.walk(ast.parse(inspect.getsource(py_scopes))):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "child_by_field_name":
            fields.update(a.value for a in node.args if isinstance(a, ast.Constant))
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_is":
            fields.update(a.value for a in node.args[1:2] if isinstance(a, ast.Constant))
        elif isinstance(node, ast.Compare) and getattr(node.left, "attr", "") == "type":
            for right in node.comparators:
                found = right.elts if isinstance(right, ast.Tuple | ast.Set) else [right]
                types.update(c.value for c in found if isinstance(c, ast.Constant))
    return types, fields


def test_every_listed_node_type_and_field_exists_in_the_python_grammar() -> None:
    missing = sorted(t for t in py_scopes.NODE_TYPES if LANGUAGE.id_for_node_kind(t, True) is None)
    assert missing == []
    assert sorted(f for f in py_scopes.FIELDS if LANGUAGE.field_id_for_name(f) is None) == []


def test_the_rules_read_only_listed_node_types_and_fields() -> None:
    types, fields = _literals_read()
    assert types and fields
    assert types - py_scopes.NODE_TYPES == set()
    assert fields - py_scopes.FIELDS == set()
    assert set(py_scopes._ROLE_RULES) <= py_scopes.NODE_TYPES

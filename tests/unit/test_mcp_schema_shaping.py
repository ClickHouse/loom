"""Unit-level checks on the per-node JSON-schema fixes the MCP transport
applies to tool descriptors, exercised through the shared `_walk_schema`
recursion + leaf rules.

The leaf rules are pure (node in / node-or-None out) so they unit-test
without spinning up the FastAPI app or the Operation registry. The last case
reads the registry: it holds every op's schema to what `without_keywords`
takes for granted.
"""

from __future__ import annotations

from typing import Any

from server.transport.mcp_schemas import (
    _leaf_redact_episodic,
    _leaf_widen_integer,
    _walk_schema,
)


def _widen_integer_to_int_or_string(schema):
    return _walk_schema(schema, _leaf_widen_integer)


def _redact_episodic_from_memory_type(schema):
    return _walk_schema(schema, _leaf_redact_episodic)


def test_widen_integer_to_anyof_int_or_string() -> None:
    schema = {
        "properties": {
            "version": {"type": "integer", "title": "Version"},
            "name": {"type": "string"},
        },
    }
    out = _widen_integer_to_int_or_string(schema)
    version = out["properties"]["version"]
    # type-ARRAY form, not anyOf blocks: same semantics, ~3x fewer listing
    # bytes across the roster's 174 integer fields (the tax is per-turn).
    assert version["type"] == ["integer", "string"]
    assert version["title"] == "Version"
    assert out["properties"]["name"] == {"type": "string"}


def test_redact_episodic_from_memory_type_enum() -> None:
    schema = {
        "properties": {
            "memory_type": {
                "enum": ["episodic", "semantic", "procedural", "preference"],
                "title": "Memory Type",
            },
        },
    }
    out = _redact_episodic_from_memory_type(schema)
    enum = out["properties"]["memory_type"]["enum"]
    assert "episodic" not in enum
    assert set(enum) == {"semantic", "procedural", "preference"}
    assert out["properties"]["memory_type"]["title"] == "Memory Type"


def test_redact_episodic_nested_in_anyof() -> None:
    schema = {
        "properties": {
            "memory_type": {
                "anyOf": [
                    {"enum": ["episodic", "semantic"]},
                    {"type": "null"},
                ],
            },
        },
    }
    out = _redact_episodic_from_memory_type(schema)
    assert out["properties"]["memory_type"]["anyOf"][0]["enum"] == ["semantic"]


def test_redact_episodic_leaves_unrelated_enums_alone() -> None:
    schema = {"properties": {"scope": {"enum": ["private", "shared"]}}}
    assert _redact_episodic_from_memory_type(schema) == schema


def test_shape_schema_strips_titles_and_identity_props() -> None:
    from server.transport.mcp_schemas import _shape_schema, _strip_org_from_input_schema

    schema = {
        "properties": {
            "query": {"type": "string", "title": "Query"},
            "org": {"type": "string"},
            "agent": {"type": "string"},
            "user_id": {"type": "string"},
            "session_id": {"type": "string"},
            "consumer": {"type": "string"},
            "namespace": {"type": "string", "title": "Namespace"},
        },
        "required": ["query", "org", "namespace"],
        "title": "CodeSearchInput",
    }
    out = _strip_org_from_input_schema(_shape_schema(schema), "code.search")
    # titles are per-turn listing noise (694 across the roster) — gone
    assert "title" not in str(out)
    # server-resolved attribution never reaches the LLM's surface...
    for hidden in ("org", "agent", "user_id", "session_id", "consumer"):
        assert hidden not in out["properties"]
    # ...but namespace stays as the power-user override, just not required
    assert "namespace" in out["properties"]
    assert out["required"] == ["query"]
    # a tracker op's namespace names a tracker index, which no default fills
    tracker = _strip_org_from_input_schema(_shape_schema(schema), "tracker.item")
    assert tracker["required"] == ["query", "namespace"]


def test_a_field_named_properties_loses_its_generated_title() -> None:
    """A key of a `properties` mapping is a field's name and what it holds is a schema
    again: a field named `properties` loses the title pydantic generates, and a field named
    `title` under it stays."""
    from pydantic import BaseModel

    from server.operations.base import strip_titles

    class Row(BaseModel):
        title: str = ""
        properties: dict[str, str] | None = None

    assert strip_titles(Row.model_json_schema()) == {
        "properties": {
            "title": {"default": "", "type": "string"},
            "properties": {
                "anyOf": [
                    {"additionalProperties": {"type": "string"}, "type": "object"},
                    {"type": "null"},
                ],
                "default": None,
            },
        },
        "type": "object",
    }
    nested = {
        "properties": {
            "properties": {
                "title": "Properties",
                "type": "object",
                "properties": {"title": {"title": "Title", "type": "string"}},
            }
        }
    }
    assert strip_titles(nested) == {
        "properties": {
            "properties": {"type": "object", "properties": {"title": {"type": "string"}}}
        }
    }


# The keywords whose value is a schema or a list of schemas, and those whose value maps
# names to schemas. The value of any other keyword is a JSON value and no schema: a
# default, an example, a constant, a discriminator's mapping from tags to references.
_SCHEMAS = frozenset(
    {
        "items",
        "prefixItems",
        "additionalItems",
        "additionalProperties",
        "contains",
        "propertyNames",
        "unevaluatedItems",
        "unevaluatedProperties",
        "contentSchema",
        "not",
        "if",
        "then",
        "else",
        "anyOf",
        "allOf",
        "oneOf",
    }
)
_NAME_KEYED = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)


def _keys(value: Any) -> set[str]:
    """Every key of every object in a JSON value."""
    if isinstance(value, dict):
        return set(value) | {k for item in value.values() for k in _keys(item)}
    if isinstance(value, list):
        return {k for item in value for k in _keys(item)}
    return set()


def _read_as_keywords(schema: Any, *, _names: bool = False) -> set[str]:
    """The keys of a schema that are no keyword and that `without_keywords` reads as one:
    each name of a mapping from names to schemas other than `properties`, and each key
    of an object inside a value that is no schema."""
    if isinstance(schema, list):
        return {k for item in schema for k in _read_as_keywords(item)}
    if not isinstance(schema, dict):
        return set()
    found: set[str] = set()
    for key, item in schema.items():
        if _names or key in _SCHEMAS:
            found |= _read_as_keywords(item)
        elif key in _NAME_KEYED:
            found |= _read_as_keywords(item, _names=True)
            if key != "properties":
                found |= set(item)
        else:
            found |= _keys(item)
    return found


def test_no_op_schema_holds_a_stripped_keyword_as_a_name_or_inside_a_value() -> None:
    """`without_keywords` reads every value as a schema: a `$defs` mapping, a `default`,
    `examples`, `const` or `enum` value, a discriminator's mapping. A definition or a tag
    named `title` or `required`, or an example object with such a key, would lose it. No
    input or output model of an op has one."""
    from server.operations.base import _TITLE
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_schemas import _OUTPUT_DROPPED, model_schema

    sample = {
        "$defs": {"title": {"title": "T", "properties": {"required": {"default": {"a": 1}}}}},
        "properties": {"enum": {"enum": [{"b": 2}], "examples": [[{"required": ["x"]}]]}},
        "discriminator": {"mapping": {"tag": "#/$defs/title"}, "propertyName": "kind"},
        "anyOf": [{"items": {"const": {"c": 3}}}],
    }
    found = _read_as_keywords(sample)
    assert found == {"title", "a", "b", "required", "c", "mapping", "propertyName", "tag"}
    stripped = _TITLE | _OUTPUT_DROPPED
    for op in OPERATIONS_BY_NAME.values():
        for model in (op.input_model, op.output_model):
            lost = _read_as_keywords(model_schema(model)) & stripped
            assert not lost, (op.name, model.__name__, sorted(lost))

"""No tool schema a listing sends holds an empty string in an `enum` or `const`, since some
model APIs refuse the whole request for one. Answers and the server's own check keep it."""

from __future__ import annotations

import copy
from collections.abc import Iterator
from itertools import combinations, product
from typing import Any

import pytest

from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.operations.toolsets import CURATED_TOOLSETS, MCP_TOOLSETS
from server.transport.mcp_schemas import (
    PLUGIN_SCHEMA_PROFILES,
    SCHEMA_PROFILES,
    model_schema,
    shaped_input_schema,
)
from server.transport.schema_empty import without_empty_values
from tests.unit.mcp_listing import listed_tools

_UNIONS = [
    "+".join(parts)
    for size in range(2, len(CURATED_TOOLSETS) + 1)
    for parts in combinations(sorted(CURATED_TOOLSETS), size)
]
_OP_OF_TOOL = {op.mcp_tool_name: op for op in ALL_OPERATIONS}


def _refused(schema: Any, path: str = "") -> Iterator[str]:
    """The path of each `enum` in `schema` that holds anything but non-empty strings, and of
    each `const` that is the empty string."""
    if isinstance(schema, list):
        for i, value in enumerate(schema):
            yield from _refused(value, f"{path}.{i}")
    elif isinstance(schema, dict):
        enum = schema.get("enum")
        if isinstance(enum, list) and not all(isinstance(v, str) and v for v in enum):
            yield f"{path}.enum"
        if schema.get("const") == "":
            yield f"{path}.const"
        for key, value in schema.items():
            yield from _refused(value, f"{path}.{key}")


@pytest.mark.parametrize("toolset", [*MCP_TOOLSETS, *_UNIONS])
def test_no_listing_holds_an_empty_value(toolset: str) -> None:
    refused = {
        (profile, code, name, path)
        for profile in (*SCHEMA_PROFILES, *PLUGIN_SCHEMA_PROFILES)
        for code in (False, True)
        for name, tool in listed_tools(toolset, profile, code=code).items()
        for path in _refused(tool["inputSchema"])
    }
    assert not refused


def test_every_op_is_clean_after_the_function() -> None:
    """An op no listing carries today is clean on the day one lists it."""
    refused = {
        op.name: paths
        for op in ALL_OPERATIONS
        if (paths := list(_refused(without_empty_values(shaped_input_schema(op)))))
    }
    assert not refused


def _fields(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each field of `schema`, and as `<definition>.<field>` each of its definitions'."""
    fields = dict(schema.get("properties", {}))
    for name, body in schema.get("$defs", {}).items():
        fields |= {f"{name}.{field}": sub for field, sub in body.get("properties", {}).items()}
    return fields


def test_where_empty_differs_from_left_out() -> None:
    """A model cannot send `""` to these fields, so their text says what leaving them out
    does. A new one needs that decision: name it here and describe it, or let its default
    be `""`."""
    described: dict[str, list[str]] = {}
    for toolset, profile in product(MCP_TOOLSETS, ("standard", "compact")):
        for name, tool in listed_tools(toolset, profile, code=True).items():
            if name not in _OP_OF_TOOL:
                continue
            op = _OP_OF_TOOL[name]
            accepted = _fields(model_schema(op.input_model))
            for path, field in _fields(tool["inputSchema"]).items():
                sent = accepted.get(path, {})
                if any(_refused(sent)) and sent.get("default") != "":
                    key = f"{op.name}.{path.rpartition('.')[2]}"
                    described.setdefault(key, []).append(field.get("description", ""))
    assert set(described) == {
        "knowledge.add.evidence_class",
        "knowledge.bulk_add.evidence_class",
        "namespace.register.clean_up_auto",
        "namespace.register_ontology.authority_class",
    }
    assert all("left out" in text for texts in described.values() for text in texts), described
    # The compact listing keeps the first sentence up to its cut: the off value comes first.
    off = described["namespace.register.clean_up_auto"]
    assert all("the empty string turns it off" in text for text in off), off


def test_output_schemas_keep_the_empty_value() -> None:
    """An answer holds `""`, and a client checks the answer against this schema."""
    said_by = listed_tools("core", "full")["loom_memory_get"]["outputSchema"]["properties"][
        "said_by"
    ]
    assert "" in said_by["enum"]


@pytest.mark.parametrize(
    ("op", "field", "left_out", "required"),
    [
        ("memory.set", "on_expire", "", {"agent": "a", "memory_key": "k", "value": "v"}),
        ("search.query", "recipe", "", {"query": "q"}),
        ("knowledge.add", "evidence_class", None, {"source_uri": "d.md", "content": "text"}),
        ("knowledge.source.add", "archived_on", None, {"name": "wiki", "kind": "web"}),
        ("namespace.register", "clean_up_auto", None, {"owner_email": "ana@example.com"}),
    ],
)
def test_empty_and_missing_both_validate(
    op: str, field: str, left_out: str | None, required: dict[str, str]
) -> None:
    model = OPERATIONS_BY_NAME[op].input_model
    call = {"org": "o", "namespace": "n", **required}
    assert getattr(model.model_validate(call), field) == left_out
    assert getattr(model.model_validate({**call, field: ""}), field) == ""


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        pytest.param(
            {"anyOf": [{"type": "string", "enum": ["a", ""]}, {"type": "null"}]},
            {"anyOf": [{"type": "string", "enum": ["a"]}, {"type": "null"}]},
            id="an enum in a branch keeps its other values and the null branch",
        ),
        pytest.param(
            {
                "anyOf": [
                    {"type": "string", "format": "date-time", "description": "branch"},
                    {"type": "string", "const": ""},
                ],
                "description": "parent",
            },
            {"type": "string", "format": "date-time", "description": "parent"},
            id="the one branch left joins its parent, whose text wins",
        ),
        pytest.param(
            {"oneOf": [{"enum": [""]}, {"type": "integer"}, {"type": "null"}]},
            {"oneOf": [{"type": "integer"}, {"type": "null"}]},
            id="two branches left stay a union",
        ),
        pytest.param(
            {"type": "string", "enum": [""]},
            {"type": "string"},
            id="an enum of the empty string alone leaves the type",
        ),
        pytest.param(
            {"type": "string", "default": ""},
            {"type": "string"},
            id="an empty default goes",
        ),
        pytest.param(
            {
                "properties": {
                    "enum": {"type": "array", "items": {"type": "string"}},
                    "const": {"type": "string"},
                    "default": {"type": "string", "default": "x"},
                }
            },
            {
                "properties": {
                    "enum": {"type": "array", "items": {"type": "string"}},
                    "const": {"type": "string"},
                    "default": {"type": "string", "default": "x"},
                }
            },
            id="a property named after a keyword is untouched",
        ),
    ],
)
def test_without_empty_values(schema: dict[str, Any], expected: dict[str, Any]) -> None:
    before = copy.deepcopy(schema)
    assert without_empty_values(schema) == expected
    assert schema == before, "without_empty_values changed its input"

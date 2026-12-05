"""User JSON survives MCP response shaping at its declared model boundary."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from pydantic import BaseModel, Field

from server.operations.payloads import Payload
from server.transport.epoch_nulls import scrub
from server.transport.lean_results import mcp_op_result
from server.transport.mcp_outcome import _coerce_bigints

USER_VALUE = {
    "recipe": "heat the oven",
    "explanation": "customer data",
    "distance": 12,
    "session_id": "customer-session",
    "nested": {"embedding_model": "customer-model", "empty": {}},
    "items": [{"recipe": "serve warm", "nullable": None}],
    "empty_string": "",
    "empty_list": [],
    "empty_object": {},
    "nullable": None,
    "zero": 0,
    "disabled": False,
    "created_at": "1970-01-01",
}


@pytest.mark.parametrize("value", [USER_VALUE, [USER_VALUE], "", [], {}, 0, False, None])
def test_memory_get_preserves_arbitrary_value(value: Any) -> None:
    original = {"found": True, "value": copy.deepcopy(value), "distance": 0.5}
    result = mcp_op_result("memory.get", original, {}, None)
    assert "value" in result
    assert result["value"] == value
    assert "distance" not in result
    assert original["value"] == value


@pytest.mark.parametrize(
    ("operation", "payload", "path"),
    [
        ("memory.get_by_id", {"value": USER_VALUE}, ("value",)),
        ("memory.list", {"entries": [{"value": USER_VALUE}]}, ("entries", 0, "value")),
        (
            "memory.bulk_get",
            {"results": {"key": {"value": USER_VALUE}}},
            ("results", "key", "value"),
        ),
        (
            "memory.bulk_get",
            {"results": {"recipe": {"value": USER_VALUE}}},
            ("results", "recipe", "value"),
        ),
        ("memory.history", {"rows": [{"value": USER_VALUE}]}, ("rows", 0, "value")),
        ("task.get", {"task": {"brief": USER_VALUE}}, ("task", "brief")),
        ("task.get", {"task": {"outcome": USER_VALUE}}, ("task", "outcome")),
        ("run.get", {"run": {"metadata": USER_VALUE}}, ("run", "metadata")),
        ("knowledge.get", {"metadata": USER_VALUE}, ("metadata",)),
        ("conversation.get", {"metadata": USER_VALUE}, ("metadata",)),
    ],
)
def test_nested_payload_boundaries(operation: str, payload: dict[str, Any], path: tuple) -> None:
    original = copy.deepcopy(payload)
    result = mcp_op_result(operation, payload, {}, None)
    for key in path:
        result = result[key]
    assert result == USER_VALUE
    assert payload == original


def test_server_search_diagnostics_still_trim() -> None:
    result = mcp_op_result(
        "memory.search",
        {
            "results": [
                {
                    "content_excerpt": "visible",
                    "explanation": "ranking detail",
                    "score_components": {"semantic": 0.9},
                }
            ],
            "retrieval_plan": "vector then lexical",
        },
        {},
        None,
    )
    assert result == {"results": [{"content_excerpt": "visible"}]}


def test_aliased_payload_union_and_model_dictionary() -> None:
    from server.transport.lean_results import lean

    class Other(BaseModel):
        other: str

    class Row(BaseModel):
        content: Payload[Any] = Field(serialization_alias="customer")
        distance: float = 0

    class Output(BaseModel):
        rows: dict[str, Row | Other]

    data = {"rows": {"key": {"customer": USER_VALUE, "distance": 0.5}}}
    assert lean(data, model=Output) == {"rows": {"key": {"customer": USER_VALUE}}}


def test_only_marked_fields_bypass_bigint_and_epoch_shaping() -> None:
    class Output(BaseModel):
        prior_value: Payload[Any]
        version: int
        created_at: str | None

    data = {
        "prior_value": {"integer": 2**60, "created_at": "1970-01-01"},
        "version": 2**60,
        "created_at": "1970-01-01",
    }
    out = scrub(Output, _coerce_bigints(data, Output))
    assert out["prior_value"] == data["prior_value"]
    assert out["version"] == str(2**60)
    assert out["created_at"] is None


def test_projected_task_rows_keep_the_dictionary_wire_contract() -> None:
    from server.tasks.api.models_task import TaskListOutput

    class Output(BaseModel):
        tasks: list[dict[str, Any]]
        truncated: bool

    expected = Output.model_json_schema()
    expected["title"] = "TaskListOutput"
    assert TaskListOutput.model_json_schema() == expected
    data = {"tasks": [{"title": "selected", "custom": None}], "truncated": False}
    assert TaskListOutput.model_validate(data).model_dump(mode="json") == data

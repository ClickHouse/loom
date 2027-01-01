"""A disclosure is a person's own dashboard call: no MCP listing or catalogue row carries
its fields on the two ops that take one, nor the dry run `memory.update_by_id` takes for
the dashboard, and a call over MCP that sends one is refused before the handler
(`Operation.person_fields`)."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.memory.api.models_labels import disclosure_sent
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import mcp_op
from server.transport import mcp_tools as mt
from server.transport.mcp_schemas import SCHEMA_PROFILES

OPS = ("memory.set", "memory.update_by_id")
DISCLOSURE_FIELDS = ("disclosure", "disclose_items", "preview_sha256")
# The dry run the dashboard's disclosure preview sends on an op that had none.
NEW_DRY_RUN = ("memory.update_by_id",)


def _listing(toolset: str, profile: str) -> list[dict]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", toolset)
    try:
        return asyncio.run(mt._tools_descriptor(schema_profile=profile))
    finally:
        monkey.undo()


def _tool(descriptors: list[dict], op_name: str) -> dict | None:
    name = OPERATIONS_BY_NAME[op_name].mcp_tool_name
    return next((d for d in descriptors if d["name"] == name), None)


# Fails when a listed tool's input schema names a disclosure field anywhere, nested in a
# definition included, or offers the dashboard's dry run on an op that had none.
@pytest.mark.parametrize("profile", SCHEMA_PROFILES)
@pytest.mark.parametrize("toolset", ["all", "core"])
def test_no_listed_schema_carries_a_disclosure_field(toolset: str, profile: str) -> None:
    descriptors = _listing(toolset, profile)
    listed = 0
    for op_name in OPS:
        tool = _tool(descriptors, op_name)
        if tool is None:
            continue
        listed += 1
        text = json.dumps(tool["inputSchema"])
        assert not [f for f in DISCLOSURE_FIELDS if f'"{f}"' in text], op_name
        if op_name in NEW_DRY_RUN:
            assert "dry_run" not in tool["inputSchema"].get("properties", {}), op_name
    # An op a listing leaves out is reached through `loom_op`, whose catalogue the next
    # case reads.
    assert listed >= 1


# Fails when `loom_op`'s catalogue names a disclosure field among an op's arguments.
def test_the_catalogue_names_no_disclosure_field() -> None:
    rows = {r["op"]: r for r in mcp_op.catalog("", toolset="all", limit=10_000)["ops"]}
    for op_name in OPS:
        text = json.dumps(rows[op_name])
        hidden = (*DISCLOSURE_FIELDS, *(("dry_run",) if op_name in NEW_DRY_RUN else ()))
        assert not [f for f in hidden if f'"{f}"' in text], op_name


# Fails when a call that sends a disclosure field could reach the handler over MCP.
@pytest.mark.parametrize("op_name", OPS)
def test_each_op_refuses_the_disclosure_fields_off_the_dashboard(op_name: str) -> None:
    op = OPERATIONS_BY_NAME[op_name]
    assert op.person_fields is disclosure_sent
    model = op.input_model
    sent = {"disclosure": {"target": "eng"}, "preview_sha256": "a" * 64}
    for name, value in sent.items():
        args = {**_minimal(op_name), name: value}
        assert disclosure_sent(model.model_validate(args)) == (name,)
    assert disclosure_sent(model.model_validate(_minimal(op_name))) == ()


def _minimal(op_name: str) -> dict:
    if op_name == "memory.set":
        return {
            "org": "acme",
            "namespace": "eng",
            "agent": "planner",
            "memory_key": "k",
            "value": "v",
        }
    return {"org": "acme", "memory_id": "00000000-0000-0000-0000-000000000001"}

"""Caller content survives handler reads and both response encoders."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.arg_check import response_body
from server.transport.lean_results import mcp_op_result
from server.transport.mcp_outcome import _coerce_bigints


def _answers(name, out):
    op = OPERATIONS_BY_NAME[name]
    wire = _coerce_bigints(out.model_dump(mode="json"), op.output_model)
    return [
        response_body(op, {}, out),
        mcp_op_result(name, wire, {}, None),
        mcp_op_result(name, wire, {"explain": True}, None),
    ]


@pytest.mark.asyncio
async def test_schema_set_get_and_clear_keep_all_properties(monkeypatch):
    from server.memory.api.models_profile import ProfileSchemaInput, ProfileSchemaSetInput
    from server.memory.app import profile_schema as app
    from server.memory.domain import profile_schema as domain

    rows = []

    async def insert(row):
        rows.append(row)

    monkeypatch.setattr(app.repo, "insert_row", insert)
    monkeypatch.setattr(app.repo, "get", AsyncMock(side_effect=lambda *a: rows[-1]))
    schema = {
        "type": "object",
        "properties": {
            name: {"type": "string", "description": "User preference"}
            for name in ("recipe", "session_id", "timezone")
        },
    }
    set_out = await app.handle_profile_schema_set(
        ProfileSchemaSetInput(org="o", namespace="n", json_schema=schema)
    )
    get_out = await app.handle_profile_schema_get(ProfileSchemaInput(org="o", namespace="n"))
    for name, out in (("profile_schema.set", set_out), ("profile_schema.get", get_out)):
        for answer in _answers(name, out):
            assert answer["json_schema"] == schema
            assert len(domain.parse(answer["json_schema"])) == 3
    cleared = await app.handle_profile_schema_clear(ProfileSchemaInput(org="o", namespace="n"))
    for answer in _answers("profile_schema.clear", cleared):
        assert answer["json_schema"] == schema
    monkeypatch.setattr(app.repo, "get", AsyncMock(return_value=None))
    absent = await app.handle_profile_schema_get(ProfileSchemaInput(org="o", namespace="n"))
    for answer in _answers("profile_schema.get", absent):
        assert answer["json_schema"] == {}


@pytest.mark.asyncio
async def test_procedure_add_match_keeps_nested_metadata(monkeypatch):
    from server.memory.api.models_procedure import ProcedureAddInput, ProcedureMatchInput
    from server.memory.app import procedure as app
    from tests.unit.test_procedure_ops import _stub_search_and_bulk

    written = []

    async def write(inp):
        written.append(inp)
        return SimpleNamespace(memory_id="id", version=123)

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", write)
    metadata = {
        "recipe": "top level",
        "nested": {
            "recipe": "user instruction",
            "nullable": None,
            "empty": {},
            "integer": 2**60,
            "items": [{"session_id": "external", "empty": []}],
        },
    }
    await app.handle_procedure_add(
        ProcedureAddInput(
            org="o",
            namespace="ns",
            name="Probe",
            situation="x",
            steps=["a", "b"],
            metadata=metadata,
        )
    )
    assert written[0].value["metadata"] == metadata
    key = written[0].memory_key
    _stub_search_and_bulk(monkeypatch, {key: written[0].value}, [key])
    out = await app.handle_procedure_match(
        ProcedureMatchInput(org="o", namespace="ns", situation="x")
    )
    for answer in _answers("procedure.match", out):
        assert answer["matches"][0]["metadata"] == metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [{"born_at": "1970-01-01"}, {"born_at": None}])
async def test_structured_profile_keeps_dates_and_missing_facts(monkeypatch, profile):
    from server.memory.api.models_profile import ProfileStructuredInput
    from server.memory.app import profile_schema as app

    schema = {
        "type": "object",
        "properties": {"born_at": {"type": "string", "description": "Date of birth"}},
    }
    monkeypatch.setattr(
        app.repo,
        "get",
        AsyncMock(return_value={"schema_json": json.dumps(schema), "schema_sha256": "sha"}),
    )
    monkeypatch.setattr(
        app.profile_sources,
        "profile_row",
        AsyncMock(
            return_value={
                "value": json.dumps(profile),
                "tags": [],
                "valid_at": datetime(2026, 1, 1),
                "memory_id": "id",
                "version": 123,
            }
        ),
    )
    monkeypatch.setattr(
        app.profile_sources, "sources_digest", AsyncMock(return_value=("digest", 1))
    )
    out = await app.handle_profile_structured(
        ProfileStructuredInput(org="o", namespace="n", agent="a", user_id="u")
    )
    assert out.profile == profile
    for answer in _answers("profile.structured", out):
        assert answer["profile"] == profile


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        {
            "recipe": "user content",
            "created_at": "1970-01-01",
            "nullable": None,
            "empty": {},
            "nested": [{"session_id": "external", "integer": 2**60}],
        },
        {},
        None,
    ],
)
async def test_learnings_list_returns_the_candidate_under_review(monkeypatch, value):
    from server.memory.api.models_learnings import LearningsListInput
    from server.memory.app import learnings as app

    row = {
        "candidate_id": "candidate",
        "memory_key": "key",
        "memory_type": "semantic",
        "proposed_value": json.dumps(value),
        "supporter_count": 1,
        "confidence_avg": 0.9,
        "supporters": ["supporter"],
        "rationale": "evidence",
        "status": "pending",
        "proposed_at": datetime(2026, 1, 1),
        "decided_at": None,
        "decided_by": "",
        "decision_reason": "",
    }
    monkeypatch.setattr(app, "private_candidates_visible", AsyncMock(return_value=True))
    monkeypatch.setattr(app.learnings_repo, "list_by_status", AsyncMock(return_value=[row]))
    out = await app.handle_learnings_list(LearningsListInput(org="o", namespace="n"))
    assert out.rows[0].proposed_value == value
    for answer in _answers("learnings.list", out):
        assert answer["rows"][0]["proposed_value"] == value

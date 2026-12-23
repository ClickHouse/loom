"""`memory_schema.propose` registers the writer's schema as `proposed`, for an
admin to accept or reject."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.memory.api.models_records import MemorySchemaRegisterInput, SchemaFieldInput
from server.memory.app import records as h
from server.memory.domain import record_constraints
from tests.unit.ch_fake import RecordingCH

_PROPOSAL = MemorySchemaRegisterInput(
    org="o",
    namespace="n",
    name="deploy",
    fields=[SchemaFieldInput(name="service", type="string")],
)


def test_propose_registers_the_schema_as_proposed(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    out = asyncio.run(h.handle_memory_schema_propose(_PROPOSAL))
    assert [r["status"] for r in ch.inserted("loom.memory_schemas")] == ["proposed"]
    assert [r["field_name"] for r in ch.inserted("loom.memory_schema_fields")] == ["service"]
    assert out.status == "proposed" and out.name == "deploy"


def test_propose_refuses_the_name_of_an_active_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proposal under an active schema's name would replace it (one row per name
    under ReplacingMergeTree); a writer's proposal never demotes an admin's schema."""
    from fastapi import HTTPException

    active = {"schema_id": "s1", "name": "deploy", "status": "active"}
    ch = RecordingCH().on("FROM loom.memory_schemas FINAL", [active]).install(monkeypatch)
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_memory_schema_propose(_PROPOSAL))
    assert e.value.status_code == 409 and e.value.detail["code"] == "SCHEMA_ACTIVE"
    assert not [s for s in ch.calls if s.kind == "insert"], "nothing is written"


def test_a_proposal_leaves_no_compiled_pattern_in_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proposal's patterns are stored for an admin to judge. The memo of compiled
    patterns holds those records are checked against, and no record is written against a
    proposed schema."""
    record_constraints._compiled.cache_clear()
    ch = RecordingCH(strict=False).install(monkeypatch)
    patterns = [rf"^SVC-\d{{{n}}}$" for n in range(1, 5)]
    proposal = _PROPOSAL.model_copy(
        update={
            "fields": [
                SchemaFieldInput(name=f"service{i}", type="string", pattern=p)
                for i, p in enumerate(patterns)
            ]
        }
    )
    out = asyncio.run(h.handle_memory_schema_propose(proposal))
    assert out.status == "proposed"
    stored = [json.loads(r["constraints"]) for r in ch.inserted("loom.memory_schema_fields")]
    assert stored == [{"pattern": p} for p in patterns]
    assert record_constraints._compiled.cache_info().currsize == 0

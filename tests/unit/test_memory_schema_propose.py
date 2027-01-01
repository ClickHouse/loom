"""`memory_schema.propose` registers the writer's schema as `proposed`, for an
admin to accept or reject."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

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


def test_the_refusal_of_a_proposal_names_the_namespace_as_one_quoted_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal of a proposal over an active schema writes the namespace
    outside `quoted_name`: the message holds it whole between single quotes, a quote
    mark of the name written as its escape."""
    from fastapi import HTTPException

    active = {"schema_id": "s1", "name": "deploy", "status": "active"}
    RecordingCH().on("FROM loom.memory_schemas FINAL", [active]).install(monkeypatch)
    proposal = _PROPOSAL.model_copy(update={"namespace": "ops' notes"})
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_memory_schema_propose(proposal))
    assert e.value.detail["message"] == (
        r"record schema 'deploy' is active in 'ops\x27 notes'; propose under another name, "
        "or ask an admin to register the change"
    )


@pytest.mark.parametrize(
    ("name", "written"),
    [
        pytest.param("deploy", "'deploy'", id="ordinary"),
        pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
        pytest.param('the "deploy" log', r"'the \x22deploy\x22 log'", id="double-quote"),
        # A variation selector renders as nothing: the name is written with its escape.
        pytest.param("deploy\ufe0f", r"'deploy\ufe0f'", id="variation-selector"),
        # A name past the bound on a listed name is not written, whole or cut.
        pytest.param("d" * 2_047, "(name not shown)", id="past-the-bound"),
    ],
)
def test_the_refusal_of_a_proposal_names_the_schema_as_one_quoted_name(
    monkeypatch: pytest.MonkeyPatch, name: str, written: str
) -> None:
    """Fails when the refusal of a proposal over an active schema writes the schema's
    name outside `quoted_name`: the message holds it whole between single quotes with
    each quote mark and each character that renders as nothing written as its escape, or
    says the name is not shown, so its length does not follow the name's."""
    from fastapi import HTTPException

    active = {"schema_id": "s1", "name": name, "status": "active"}
    RecordingCH().on("FROM loom.memory_schemas FINAL", [active]).install(monkeypatch)
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_memory_schema_propose(_PROPOSAL.model_copy(update={"name": name})))
    assert e.value.detail["message"] == (
        f"record schema {written} is active in 'n'; propose under another name, or ask an "
        "admin to register the change"
    )


def test_a_proposal_over_an_active_schema_is_refused_before_its_fields_are_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the field check moves before the read of the name under ClickHouse: a
    proposal over an active schema is told `SCHEMA_ACTIVE`, whatever its fields hold."""
    from fastapi import HTTPException

    active = {"schema_id": "s1", "name": "deploy", "status": "active"}
    RecordingCH().on("FROM loom.memory_schemas FINAL", [active]).install(monkeypatch)
    fields = [SchemaFieldInput(name="service", type="string", pattern="(")]
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_memory_schema_propose(_PROPOSAL.model_copy(update={"fields": fields})))
    assert e.value.status_code == 409 and e.value.detail["code"] == "SCHEMA_ACTIVE"


@pytest.mark.parametrize(
    ("name", "written"),
    [
        pytest.param("bad-name!", "'bad-name!'", id="ordinary"),
        pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
        pytest.param("amount\ufe0f", r"'amount\ufe0f'", id="variation-selector"),
        pytest.param("f" * 2_047, "(name not shown)", id="past-the-bound"),
    ],
)
def test_a_proposal_writes_a_field_name_it_refuses_as_one_quoted_name(
    monkeypatch: pytest.MonkeyPatch, name: str, written: str
) -> None:
    """Fails when `memory_schema.propose` writes a field name it refuses outside
    `quoted_name`: the message holds it whole between single quotes with a quote mark and
    a character that renders as nothing written as its escape, or says the name is not
    shown, so its length does not follow the name's. Nothing is stored."""
    from fastapi import HTTPException

    ch = RecordingCH(strict=False).install(monkeypatch)
    proposal = _PROPOSAL.model_copy(update={"fields": [SchemaFieldInput(name=name)]})
    with pytest.raises(HTTPException) as e:
        asyncio.run(h.handle_memory_schema_propose(proposal))
    assert e.value.status_code == 400
    assert e.value.detail == {"code": "BAD_FIELD_NAME", "message": f"invalid field name {written}"}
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


def test_a_declarations_fields_are_checked_off_the_event_loops_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a declaration's patterns compile on the event loop's thread: those of
    one schema can take seconds, during which the process would serve no other request."""
    checked: list[int] = []
    real = record_constraints.validate_shape

    def validate_shape(*args: Any, **kw: Any) -> str | None:
        checked.append(threading.get_ident())
        return real(*args, **kw)

    async def declared() -> int:
        await h.handle_memory_schema_propose(_PROPOSAL)
        await h.handle_memory_schema_register(_PROPOSAL)
        return threading.get_ident()

    monkeypatch.setattr(record_constraints, "validate_shape", validate_shape)
    RecordingCH(strict=False).install(monkeypatch)
    loop_thread = asyncio.run(declared())
    assert len(checked) == 2 and loop_thread not in checked

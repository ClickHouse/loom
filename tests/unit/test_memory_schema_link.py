"""A record schema's `link` through `memory_schema.register`, `.propose`, `.approve` and
`.list` under the ClickHouse authority: it is checked, then held until every live replica
stores it, then stored as `link_json` with the title field register chose; a schema
without one stores ''; approval carries it, and the list serves it."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.domain import relations
from server.identity.domain.relations import RelationDef
from server.knowledge.app import findings
from server.memory.api.models_records import (
    MemorySchemaDecisionInput,
    MemorySchemaListInput,
    MemorySchemaRegisterInput,
    SchemaFieldInput,
    SchemaLinkInput,
)
from server.memory.app import records as h
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "eng"
FIELDS = [
    SchemaFieldInput(name="item", type="string", identity=True),
    SchemaFieldInput(name="summary", type="string", required=True),
    SchemaFieldInput(name="detail", type="string"),
]
STORED = '{"address_field":"item","relation":"suspected_cause","title_field":"summary"}'


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace registers `suspected_cause`; `at` says whether every live replica
    stores links, and `reads` counts the fleet reads."""
    state: dict[str, Any] = {"at": True, "reads": 0}

    async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
        return relations.index([RelationDef("suspected_cause", to_types=("item:record",))])

    async def fleet_at(_ch: Any, migration: int) -> bool:
        assert migration == findings.FINDINGS_MIGRATION
        state["reads"] += 1
        return bool(state["at"])

    monkeypatch.setattr(findings, "load_relations", load_relations)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return state


def schema(name: str = "finding", **link: Any) -> MemorySchemaRegisterInput:
    return MemorySchemaRegisterInput(
        org=ORG,
        namespace=NS,
        name=name,
        description="An agent's finding about an item",
        fields=FIELDS,
        link=SchemaLinkInput(**link) if link else None,
    )


def test_register_stores_the_link_with_the_title_field_it_chose(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    out = asyncio.run(
        h.handle_memory_schema_register(schema(relation="Suspected Cause", address_field="item"))
    )

    (row,) = ch.inserted("loom.memory_schemas")
    assert row["link_json"] == STORED
    assert out.status == "active" and out.field_count == 3


def test_register_stores_a_sent_title_field(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    asyncio.run(
        h.handle_memory_schema_register(
            schema(relation="suspected_cause", address_field="item", title_field="detail")
        )
    )

    (row,) = ch.inserted("loom.memory_schemas")
    assert json.loads(row["link_json"])["title_field"] == "detail"


def test_register_without_a_link_stores_none_and_reads_no_fleet(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    asyncio.run(h.handle_memory_schema_register(schema()))

    (row,) = ch.inserted("loom.memory_schemas")
    assert row["link_json"] == ""
    assert fleet["reads"] == 0


def test_a_link_on_a_built_in_kinds_schema_is_refused(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(
            h.handle_memory_schema_register(
                schema("decision", relation="suspected_cause", address_field="item")
            )
        )

    assert refused.value.extra == {"reason": "invalid_link", "field": "link"}
    assert ch.calls == [] and fleet["reads"] == 0


def test_an_invalid_link_is_refused_before_the_fleet_is_read(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(h.handle_memory_schema_register(schema(relation="nope", address_field="item")))

    assert refused.value.extra == {"reason": "relation_unknown", "field": "link.relation"}
    assert ch.calls == [] and fleet["reads"] == 0


def test_before_every_replica_stores_links_a_link_is_refused_and_nothing_written(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    fleet["at"] = False
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(OverloadedError) as refused:
        asyncio.run(
            h.handle_memory_schema_register(
                schema(relation="suspected_cause", address_field="item")
            )
        )

    assert (refused.value.message, refused.value.extra) == (
        machines.ROLLOUT_INCOMPLETE,
        {"retry_after_s": 30, "reason": "rollout_incomplete"},
    )
    assert ch.calls == []


def test_a_proposal_is_checked_the_same_way(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError):
        asyncio.run(
            h.handle_memory_schema_propose(schema(relation="suspected_cause", address_field="x"))
        )
    assert ch.calls == []

    asyncio.run(
        h.handle_memory_schema_propose(schema(relation="suspected_cause", address_field="item"))
    )
    (row,) = ch.inserted("loom.memory_schemas")
    assert (row["status"], row["link_json"]) == ("proposed", STORED)


def test_approval_carries_the_link(monkeypatch: pytest.MonkeyPatch) -> None:
    proposed = {
        "schema_id": "00000000-0000-0000-0000-000000000001",
        "name": "finding",
        "description": "An agent's finding about an item",
        "status": "proposed",
        "link_json": STORED,
    }
    ch = RecordingCH().on("FROM loom.memory_schemas FINAL", [proposed]).install(monkeypatch)
    out = asyncio.run(
        h.handle_memory_schema_approve(
            MemorySchemaDecisionInput(org=ORG, namespace=NS, name="finding", decision="approve")
        )
    )

    (row,) = ch.inserted("loom.memory_schemas")
    assert (row["status"], row["link_json"]) == ("active", STORED)
    assert out.updated


@pytest.mark.parametrize(
    ("link_json", "served"),
    [
        (
            STORED,
            {"relation": "suspected_cause", "address_field": "item", "title_field": "summary"},
        ),
        (
            '{"address_field":"item","relation":"suspected_cause","title_field":""}',
            {"relation": "suspected_cause", "address_field": "item", "title_field": None},
        ),
        ("", None),
        ('{"relation":', None),
    ],
)
def test_the_list_serves_the_link_and_null_for_none_or_one_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, link_json: str, served: dict[str, Any] | None
) -> None:
    row = {
        "schema_id": "00000000-0000-0000-0000-000000000001",
        "name": "finding",
        "description": "",
        "status": "active",
        "link_json": link_json,
    }
    field = {"field_name": "item", "field_type": "string", "required": True, "identity": True}
    ch = RecordingCH().on("FROM loom.memory_schemas FINAL", [row])
    ch.on("FROM loom.memory_schema_fields", [field]).install(monkeypatch)
    out = asyncio.run(h.handle_memory_schema_list(MemorySchemaListInput(org=ORG, namespace=NS)))

    (summary,) = out.schemas
    got = summary.link.model_dump() if summary.link is not None else None
    assert got == served

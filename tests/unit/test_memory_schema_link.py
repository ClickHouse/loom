"""A record schema's `link` through `memory_schema.register`, `.propose`, `.approve` and
`.list` under the ClickHouse authority: it is checked, then held until every live replica
stores it, then stored as `link_json` with the title field register chose; a schema
without one stores ''; approval carries it, and the list serves it. The inline
registration of `memory.set_from_messages` leaves a schema that declares a link as
stored."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.app import findings
from server.memory.api.models_records import (
    MemorySchemaDecisionInput,
    MemorySchemaListInput,
    MemorySchemaRegisterInput,
    SchemaFieldInput,
    SchemaLinkInput,
)
from server.memory.app import records as h
from server.memory.app.inline_records import _write_inline_record_projection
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
        return relations.index(
            [
                RelationDef("suspected_cause", to_types=("item:record",)),
                RelationDef(
                    "graded_cause",
                    to_types=("item:record",),
                    attributes=(AttributeDef("severity", "keyword", required=True),),
                ),
            ]
        )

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


def test_a_relation_that_requires_an_attribute_is_refused(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    """A finding carries no attribute, so every write under such a relation would be
    refused: the declaration is."""
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(
            h.handle_memory_schema_register(schema(relation="graded_cause", address_field="item"))
        )

    assert refused.value.extra == {"reason": "attribute_missing", "field": "link.relation"}
    assert ch.calls == [] and fleet["reads"] == 0


def test_a_link_by_a_decision_relation_is_refused_on_any_schema(
    monkeypatch: pytest.MonkeyPatch, fleet: dict[str, Any]
) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(
            h.handle_memory_schema_register(schema(relation="decided_in", address_field="item"))
        )

    assert refused.value.extra == {"reason": "relation_reserved", "field": "link.relation"}
    assert refused.value.message.rstrip(".").endswith(
        "use another relation, registered under a name of your own"
    )
    with pytest.raises(ValidationError) as decision:
        asyncio.run(
            h.handle_memory_schema_register(
                schema("decision", relation="decided_in", address_field="item")
            )
        )
    assert decision.value.extra == {"reason": "invalid_link", "field": "link"}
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
    # The name is read first, so a proposal over an active schema is refused before its
    # fields and link are checked.
    assert [c.kind for c in ch.calls] == ["query_one"] and not ch.inserted("loom.memory_schemas")

    asyncio.run(
        h.handle_memory_schema_propose(schema(relation="suspected_cause", address_field="item"))
    )
    (row,) = ch.inserted("loom.memory_schemas")
    assert (row["status"], row["link_json"]) == ("proposed", STORED)


# A link whose address field, title field or relation holds a quote mark, and the refusal
# that names it.
_QUOTE = {"relation": "suspected_cause", "address_field": "item"}
_QUOTED_LINKS = [
    pytest.param(
        _QUOTE | {"address_field": "it's"},
        {"reason": "invalid_link", "field": "link.address_field"},
        r"link.address_field names no field of this schema: 'it\x27s'.",
        id="address-field",
    ),
    pytest.param(
        _QUOTE | {"title_field": 'a "b"'},
        {"reason": "invalid_link", "field": "link.title_field"},
        r"link.title_field must name another string field of this schema: 'a \x22b\x22'.",
        id="title-field",
    ),
    pytest.param(
        _QUOTE | {"relation": "it's"},
        {"reason": "relation_unknown", "field": "link.relation"},
        r"link.relation 'it\x27s': this namespace has not registered it.",
        id="relation",
    ),
]


@pytest.mark.parametrize(
    ("handler", "reads"),
    [
        pytest.param(h.handle_memory_schema_register, [], id="register"),
        # A proposal reads the name first (`test_a_proposal_is_checked_the_same_way`).
        pytest.param(h.handle_memory_schema_propose, ["query_one"], id="propose"),
    ],
)
@pytest.mark.parametrize(("link", "extra", "told"), _QUOTED_LINKS)
def test_a_link_refusal_writes_the_name_the_link_sent_as_one_quoted_name(
    monkeypatch: pytest.MonkeyPatch,
    fleet: dict[str, Any],
    handler: Any,
    reads: list[str],
    link: dict[str, str],
    extra: dict[str, str],
    told: str,
) -> None:
    """Fails when `memory_schema.register` or `.propose` refuses a schema's `link` with
    the address field, the title field or the relation it sent written outside
    `quoted_name`: the message holds the name whole between single quotes, with a quote
    mark written as its escape. Nothing is stored and the fleet is not read."""
    ch = RecordingCH(strict=False).install(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(handler(schema(**link)))

    assert refused.value.message == f"Not registered: {told}"
    assert refused.value.extra == extra
    assert [c.kind for c in ch.calls] == reads and fleet["reads"] == 0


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
        # read, but past this build's bounds of a link's names
        ('{"address_field":"item","relation":"' + "r" * 65 + '"}', None),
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


@pytest.mark.parametrize(("link_json", "registered"), [(STORED, False), ("", True)])
def test_the_inline_registration_leaves_a_linked_schema_as_stored(
    monkeypatch: pytest.MonkeyPatch, link_json: str, registered: bool
) -> None:
    """`memory.set_from_messages` registers the fields it inferred over a schema of the
    record's key, but not over one that declares a link, whose link that would drop: the
    record is written against the stored schema."""
    calls: list[str] = []

    async def schema_row(org: str, namespace: str, name: str) -> dict[str, Any]:
        return {"name": name, "status": "active", "link_json": link_json}

    async def register(inp: MemorySchemaRegisterInput) -> None:
        calls.append(f"register {inp.name}")

    async def record_write(inp: Any) -> None:
        calls.append(f"write {inp.schema_name}")

    monkeypatch.setattr(h, "schema_row", schema_row)
    monkeypatch.setattr(h, "handle_memory_schema_register", register)
    monkeypatch.setattr(h, "handle_memory_record_write", record_write)
    inp = SimpleNamespace(
        org=ORG,
        namespace=NS,
        agent="bot",
        user_id="-",
        session_id="-",
        memory_key="finding",
        source_class=None,
    )

    assert asyncio.run(
        _write_inline_record_projection(inp, {"item": "x"}, {"item": "string"}, evidence_ids=[])
    )
    assert calls == [*(["register finding"] if registered else []), "write finding"]


@pytest.mark.parametrize("declared", [None, "imported", "external"])
def test_the_inline_record_takes_the_class_its_request_declared(
    monkeypatch: pytest.MonkeyPatch, declared: str | None
) -> None:
    """Fails when the record `memory.set_from_messages` writes from an imported transcript
    is stored by its writer's class alone (`asserted`), so its reads would serve the
    transcript's text unfenced."""
    written: list[Any] = []

    async def schema_row(org: str, namespace: str, name: str) -> dict[str, Any]:
        return {"name": name, "status": "active", "link_json": ""}

    async def register(inp: MemorySchemaRegisterInput) -> None:
        return None

    async def record_write(inp: Any) -> None:
        written.append(inp)

    monkeypatch.setattr(h, "schema_row", schema_row)
    monkeypatch.setattr(h, "handle_memory_schema_register", register)
    monkeypatch.setattr(h, "handle_memory_record_write", record_write)
    inp = SimpleNamespace(
        org=ORG,
        namespace=NS,
        agent="bot",
        user_id="-",
        session_id="-",
        memory_key="finding",
        source_class=declared,
    )
    record = {"item": "x"}
    assert asyncio.run(
        _write_inline_record_projection(inp, record, {"item": "string"}, evidence_ids=[])
    )
    [sent] = written
    assert sent.source_class == declared
    assert h._record_class(sent) == (declared or "asserted")

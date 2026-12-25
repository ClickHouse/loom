"""facts.list and facts.related serve the accepted type a write stored, and stop serving
it once the row that gave it is deleted, against the real tables.

A type comes only from an extraction's reply, so the test hands `memory.bulk_set` the
types an extraction would, as `memory.set_from_messages` does in process.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.identity.api.models_namespace_catalog import (  # noqa: E402
    NamespaceRegisterOntologyInput,
)
from server.identity.app.namespace_ontology import (  # noqa: E402
    handle_namespace_register_ontology,
)
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry  # noqa: E402
from server.memory.api.models_facts import FactsListInput, FactsRelatedInput  # noqa: E402
from server.memory.app.bulk_set import handle_memory_bulk_set  # noqa: E402
from server.memory.app.facts import handle_facts_list, handle_facts_related  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

AGENT = "facts-entity-types-test"


@pytest.fixture(autouse=True)
async def _ch_client_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _entry(key: str, value: str) -> _BulkSetEntry:
    return _BulkSetEntry(
        memory_key=key,
        value=value,
        entities=["billing api", "ledger"],
        relations=[("billing api", "depends_on", "ledger")],
    )


async def _subject_type(org: str, ns: str, want: str) -> str:
    """The `subject_type` of the stored triple, read until it is `want` or 5 s pass: the
    projections insert asynchronously."""
    got = None
    for _ in range(25):
        out = await handle_facts_list(
            FactsListInput(org=org, namespace=ns, subject="billing api", limit=10)
        )
        got = out.rows[0].subject_type if out.rows else None
        if got == want:
            break
        await asyncio.sleep(0.2)
    return str(got)


async def test_the_facts_reads_serve_a_live_rows_type_only() -> None:
    org = unique_org("facts-types")
    ns = f"types-{uuid.uuid4().hex[:8]}"
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=ns, kind="entity_type", name="service", status="accepted"
        )
    )
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org, namespace=ns, agent=AGENT, entries=[_entry("typed", "billing api uses ledger")]
        ),
        entity_types={"typed": {"billing api": "service"}},
    )
    # A second row states the same fact with no type, so the fact outlives the first row.
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org,
            namespace=ns,
            agent=AGENT,
            entries=[_entry("plain", "billing api reads from ledger")],
        )
    )
    assert await _subject_type(org, ns, "service") == "service"
    out = await handle_facts_list(
        FactsListInput(org=org, namespace=ns, subject="billing api", limit=10)
    )
    assert {(r.subject_type, r.object_type) for r in out.rows} == {("service", "")}
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api")
    )
    assert related.entity_type == "service"

    # Contract: the typed row goes, its vote with it, and the fact stays on the other row.
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await handle_memory_delete(
        MemoryDeleteInput(org=org, namespace=ns, agent=AGENT, memory_key="typed")
    )
    assert await _subject_type(org, ns, "") == ""
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api")
    )
    assert related.entity_type == ""


async def _register(org: str, ns: str, kind: str, name: str, **fields: str) -> None:
    await handle_namespace_register_ontology(
        NamespaceRegisterOntologyInput(
            org=org, namespace=ns, kind=kind, name=name, status="accepted", **fields
        )
    )


async def test_a_type_filter_keeps_the_type_and_its_subtypes_on_every_read() -> None:
    # Fails when a filter misses a subtype, keeps a parent type, tests a fact read from an
    # inverse against its stored ends, or a walk passes through a node of another type.
    from server.identity.api.models_namespace_catalog import NamespaceListOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_list_ontology
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import after_write
    from server.memory.app.facts import handle_facts_traverse

    org = unique_org("facts-type-filters")
    ns = f"typed-{uuid.uuid4().hex[:8]}"
    # Three levels, service > microservice > worker, and team beside them.
    await _register(org, ns, "entity_type", "service")
    await _register(org, ns, "entity_type", "microservice", parent_type="service")
    await _register(org, ns, "entity_type", "worker", parent_type="microservice")
    await _register(org, ns, "entity_type", "team")
    await _register(org, ns, "relation_verb", "owns", inverse="owned_by")
    typed = {
        "gateway": "service",
        "billing api": "microservice",
        "ledger": "worker",
        "finance": "team",
    }
    facts = {
        "calls": ("gateway", "calls", "billing api"),
        "depends": ("billing api", "depends_on", "ledger"),
        # Stored under the inverse: read as `finance owns ledger`.
        "owner": ("ledger", "owned_by", "finance"),
    }
    entries = [
        _BulkSetEntry(memory_key=key, value=" ".join(f), entities=[f[0], f[2]], relations=[f])
        for key, f in facts.items()
    ]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=entries),
        entity_types={key: {f[0]: typed[f[0]], f[2]: typed[f[2]]} for key, f in facts.items()},
    )
    await after_write.drain()
    assert await _subject_type(org, ns, "microservice") == "microservice"
    rows = await handle_facts_list(
        FactsListInput(org=org, namespace=ns, subject="gateway", object_type="service")
    )
    assert [(r.object, r.object_type) for r in rows.rows] == [("billing api", "microservice")]
    rows = await handle_facts_list(
        FactsListInput(org=org, namespace=ns, subject="gateway", object_type="worker")
    )
    assert rows.rows == []
    # No anchor: the type's entities are bound on the end served, so the inverse-stored
    # fact is found by its served subject.
    rows = await handle_facts_list(FactsListInput(org=org, namespace=ns, subject_type="team"))
    assert [(r.subject, r.relation, r.object, r.subject_type) for r in rows.rows] == [
        ("finance", "owns", "ledger", "team")
    ]

    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api", neighbor_type="microservice")
    )
    assert [(e.entity, e.entity_type) for e in related.related] == [("ledger", "worker")]

    walk = await handle_facts_traverse(
        FactsTraverseInput(
            org=org, namespace=ns, seed_entity="gateway", max_hops=3, node_types=["microservice"]
        )
    )
    nodes = {(n.entity, n.entity_type) for n in walk.nodes if n.entity != walk.seed}
    assert nodes == {("billing api", "microservice"), ("ledger", "worker")}

    listed = await handle_namespace_list_ontology(
        NamespaceListOntologyInput(org=org, namespace=ns, kind="entity_type", counts=True)
    )
    assert listed.type_counts == {"microservice": 1, "service": 1, "team": 1, "worker": 1}


async def test_an_anchored_filter_reads_a_type_an_unanchored_one_is_refused_for() -> None:
    # Fails when the anchored read goes through the type set, which a type of more than
    # 10,000 entities cannot bind, or when the unanchored one is not refused.
    from server.core.ch import get_client
    from server.core.errors import ValidationError
    from server.memory.app import after_write
    from server.memory.app.type_filter import TYPE_SET_MAX
    from server.memory.store import entity_type_rows

    org = unique_org("facts-type-broad")
    ns = f"broad-{uuid.uuid4().hex[:8]}"
    await _register(org, ns, "entity_type", "service")
    await _register(org, ns, "entity_type", "microservice", parent_type="service")
    await handle_memory_bulk_set(
        MemoryBulkSetInput(
            org=org, namespace=ns, agent=AGENT, entries=[_entry("typed", "billing api uses ledger")]
        ),
        entity_types={"typed": {"billing api": "service"}},
    )
    await after_write.drain()
    # The type rows of more services than an unanchored filter binds, with no memory row
    # behind them: the set read counts type rows, the vote checks each row's holder.
    await entity_type_rows.insert_rows(
        get_client(),
        [
            {
                "org": org,
                "namespace": ns,
                "entity": f"svc-{i}",
                "entity_type": "service",
                "memory_id": uuid.uuid4(),
                "user_id": "-",
                "content_sha256": "0" * 64,
                "agent": AGENT,
                "session_id": "-",
                "memory_key": f"svc-{i}",
            }
            for i in range(TYPE_SET_MAX + 1)
        ],
    )
    assert await _subject_type(org, ns, "service") == "service"

    with pytest.raises(ValidationError) as refused:
        await handle_facts_list(FactsListInput(org=org, namespace=ns, subject_type="service"))
    assert refused.value.extra == {"reason": "entity_type_too_broad", "entity_type": "service"}
    assert str(refused.value).endswith("or name a subtype (microservice)")

    for anchor in ({"subject": "billing api"}, {"entity": "billing api"}):
        out = await handle_facts_list(
            FactsListInput(org=org, namespace=ns, subject_type="service", **anchor)
        )
        assert [(r.subject, r.relation, r.object, r.subject_type) for r in out.rows] == [
            ("billing api", "depend_on", "ledger", "service")
        ], anchor
        assert not out.truncated

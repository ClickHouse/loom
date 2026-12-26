"""facts.list, facts.related, memory.get and memory.get_by_id serve the accepted type a
write stored in its `entity_types`, and stop serving it once the row that gave it is
deleted, against the real tables. A point write over an unchanged value re-types or clears
it, one that sends no `entities` types those its row keeps, a pair whose type does not
resolve keeps its entity's type, a revision that sends none keeps the type of each entity
its new value still names, and a map clears the typings a value its row held before
brings back. A type filter on the facts reads keeps the type and its subtypes, and an
unanchored one refuses a type too broad to bind."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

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


_NAMED = {
    "entities": ["billing api", "ledger"],
    "relations": [("billing api", "depends_on", "ledger")],
}


def _entry(key: str, value: str, **kw: Any) -> _BulkSetEntry:
    return _BulkSetEntry(memory_key=key, value=value, **_NAMED, **kw)


async def _accepting(*types: str) -> tuple[str, str]:
    """A new namespace that accepts `types` as entity types."""
    org = unique_org("facts-types")
    ns = f"types-{uuid.uuid4().hex[:8]}"
    for name in types:
        await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=org, namespace=ns, kind="entity_type", name=name, status="accepted"
            )
        )
    return org, ns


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
    org, ns = await _accepting("service")
    typed = _entry("typed", "billing api uses ledger", entity_types={"Billing API": "Service"})
    out = await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=[typed])
    )
    assert out.types_resolved == 1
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


async def test_a_bulk_proposal_is_typed_with_its_triples_and_counts_once_accepted() -> None:
    """A batch its writer reviews lands as proposals, whose triples and types are written
    with them: neither is served while the proposal waits, and the acceptance, which keeps
    the row's id and value, serves the type the writer sent."""
    from server.identity.app.reviewers import Reviewer
    from server.memory.app import proposals
    from server.memory.app.projections import value_sha256

    org, ns = await _accepting("service")
    held = _entry("held", "billing api uses ledger", entity_types={"Billing API": "Service"})
    batch = MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, session_id="s1", entries=[held])
    batch._propose = True
    out = await handle_memory_bulk_set(batch)
    assert (out.proposed, out.types_resolved) == (["held"], 1)
    # Its triple is stored, so the note on its verb is answered.
    assert [n.reason for n in out.written[0].ontology_notes] == ["unregistered"]
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="billing api")
    )
    assert related.entity_type == ""
    (accepted,) = await proposals.decide(
        org,
        ns,
        ["held"],
        "accept",
        actor="user:reviewer",
        # A single-user server's one person, who accepts with no proposer to be
        # independent of.
        decider=proposals.Decider(reviewer=Reviewer(frozenset({"reviewer"}), single_user=True)),
        approved_sha256={"held": value_sha256(held)},
    )
    assert accepted.status == "active", accepted
    assert await _subject_type(org, ns, "service") == "service"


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
        _BulkSetEntry(
            memory_key=key,
            value=" ".join(f),
            entities=[f[0], f[2]],
            relations=[f],
            entity_types={f[0]: typed[f[0]], f[2]: typed[f[2]]},
        )
        for key, f in facts.items()
    ]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=entries)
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

    # A writer's `{}` over the unchanged value clears `finance`, which only that row typed:
    # the type set still finds its earlier type row, and the vote leaves it out.
    f = facts["owner"]
    cleared = _BulkSetEntry(
        memory_key="owner", value=" ".join(f), entities=[f[0], f[2]], relations=[f], entity_types={}
    )
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=[cleared])
    )
    rows = await handle_facts_list(FactsListInput(org=org, namespace=ns, subject_type="team"))
    assert rows.rows == []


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
    typed = _entry("typed", "billing api uses ledger", entity_types={"billing api": "service"})
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=[typed])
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


async def test_a_point_write_retypes_and_clears_an_unchanged_value_and_a_revision_keeps_it() -> (
    None
):
    from server.memory.api.models_crud import MemoryGetInput, MemorySetInput, MemoryUpdateInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.app.update import handle_memory_update
    from server.memory.app.write import handle_memory_set

    org, ns = await _accepting("service", "team")

    async def say(**types: str) -> None:
        body = MemorySetInput(
            org=org,
            namespace=ns,
            agent=AGENT,
            memory_key="k",
            value="billing api uses ledger",
            entity_types=types,
            **_NAMED,
        )
        await handle_memory_set(body)

    await say(**{"billing api": "service"})
    assert await _subject_type(org, ns, "service") == "service"
    # The same value again: the later typing of the row takes effect, a clear included.
    await say(**{"billing api": "team"})
    assert await _subject_type(org, ns, "team") == "team"
    await say()
    assert await _subject_type(org, ns, "") == ""
    await say(**{"billing api": "service"})
    assert await _subject_type(org, ns, "service") == "service"
    # A new value that sends no types keeps the type of the entities it still names.
    await handle_memory_update(
        MemoryUpdateInput(
            org=org, namespace=ns, memory_key="k", value="billing api now reads from ledger"
        )
    )
    got = await handle_memory_get(
        MemoryGetInput(org=org, namespace=ns, agent=AGENT, memory_key="k", with_entity_types=True)
    )
    assert "now reads" in str(got.value)
    assert got.entity_types == {"billing api": "service"}


async def test_a_restatement_with_no_entities_types_its_rows_and_a_bad_pair_keeps_its_type() -> (
    None
):
    """A write that restates the value with no `entities` names the ones its row keeps, so
    its map types `acme`, which only they name, with no `entity_not_named`; a pair whose
    type does not resolve draws a note and leaves its entity's type as it was.
    `memory.get_by_id` reads the same types."""
    from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemorySetInput
    from server.memory.app.handlers import handle_memory_get, handle_memory_get_by_id
    from server.memory.app.write import handle_memory_set

    org, ns = await _accepting("service", "team")

    async def say(types: dict[str, str], **named: Any) -> Any:
        body = MemorySetInput(
            org=org,
            namespace=ns,
            agent=AGENT,
            memory_key="k",
            value="billing api uses ledger for acme",
            relations=_NAMED["relations"],
            entity_types=types,
            **named,
        )
        return await handle_memory_set(body)

    def type_notes(out: Any) -> list[tuple[str, str]]:
        """The write's notes on its `entity_types` (its relation verb is unregistered)."""
        return [(n.name, n.reason) for n in out.ontology_notes if n.kind == "entity_type"]

    async def types_until(want: dict[str, str]) -> Any:
        """The row's types, read until they are `want` or 5 s pass: the projections insert
        asynchronously."""
        got = None
        for _ in range(25):
            ask = MemoryGetInput(
                org=org, namespace=ns, agent=AGENT, memory_key="k", with_entity_types=True
            )
            got = (await handle_memory_get(ask)).entity_types
            if got == want:
                break
            await asyncio.sleep(0.2)
        return got

    first = await say({"acme": "service"}, entities=["billing api", "ledger", "acme"])
    assert await types_until({"acme": "service"}) == {"acme": "service"}
    assert type_notes(await say({"acme": "team"})) == []
    assert await types_until({"acme": "team"}) == {"acme": "team"}
    typo = await say({"acme": "teem", "ledger": "service"})
    assert type_notes(typo) == [("teem", "type_unregistered")]
    kept = {"acme": "team", "ledger": "service"}
    assert await types_until(kept) == kept
    got = await handle_memory_get_by_id(
        MemoryGetByIdInput(org=org, memory_id=first.memory_id, with_entity_types=True)
    )
    assert got.found and got.entity_types == kept


async def test_a_map_clears_the_typings_its_rows_value_held_before() -> None:
    """A row keeps its id across its values, so a value it held before brings back the type
    rows an earlier write gave that value. A map sent with the value clears each typing it
    leaves out of an entity the write or the row it replaces names: over a value written
    again with `{}`, and over a restatement that names other entities now."""
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set
    from server.memory.store import entity_type_rows

    org, ns = await _accepting("service", "team")

    async def write(value: str, types: dict[str, str] | None, entities: list[str]) -> None:
        body = MemorySetInput(
            org=org,
            namespace=ns,
            agent=AGENT,
            memory_key="k",
            value=value,
            entities=entities,
            entity_types=types,
        )
        await handle_memory_set(body)

    async def acme_until(want: str) -> str:
        """acme's type by the vote, read until it is `want` or 5 s pass: the type rows
        insert asynchronously."""
        got = None
        for _ in range(25):
            voted = await entity_type_rows.entity_types(
                get_client(), org=org, namespace=ns, entities=["acme"], accepted=("team",)
            )
            got = voted.get("acme", "")
            if got == want:
                break
            await asyncio.sleep(0.2)
        return str(got)

    await write("acme renewed", {"acme": "team"}, ["acme"])
    assert await acme_until("team") == "team"
    await write("bob left", None, ["bob"])
    assert await acme_until("") == ""
    # The first value again: its type row votes until the map's clear lands.
    await write("acme renewed", {}, ["acme"])
    assert await acme_until("") == ""
    await write("acme renewed", {"acme": "team"}, ["acme"])
    assert await acme_until("team") == "team"
    # The same value, naming `acme corp` now: the row it replaces named acme.
    await write("acme renewed", {}, ["acme corp"])
    assert await acme_until("") == ""

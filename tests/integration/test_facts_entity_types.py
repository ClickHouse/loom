"""facts.list, facts.related, memory.get and memory.get_by_id serve the accepted type a
write stored in its `entity_types`, and stop serving it once the row that gave it is
deleted, against the real tables. A point write over an unchanged value re-types or clears
it, one that sends no `entities` types those its row keeps, a pair whose type does not
resolve keeps its entity's type, a revision that sends none keeps the type of each entity
its new value still names, and a map clears the typings a value its row held before
brings back. A type filter on the facts reads keeps the type and its subtypes, and an
unanchored one refuses a type too broad to bind. memory.search keeps the rows naming an
entity of a type."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid
from collections.abc import Iterator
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


async def _typed_rows(org: str, ns: str, want: int) -> int:
    """The namespace's type rows, read until there are `want` or 5 s pass: the projection
    inserts asynchronously."""
    from server.core.ch import get_client

    got = 0
    for _ in range(25):
        row = await get_client().query_one(
            "SELECT count() AS n FROM loom.entity_type_rows "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": org, "ns": ns},
        )
        got = int(row["n"]) if row else 0
        if got >= want:
            break
        await asyncio.sleep(0.2)
    return got


async def _search_keys(org: str, ns: str, query: str, **fields: object) -> list[str]:
    """The keys `memory.search` serves, in order, under the auth bound at the call."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search_op

    out = await handle_memory_search_op(
        MemorySearchInput(
            org=org, namespace=ns, agent=AGENT, query=query, auto_touch=False, **fields
        )
    )
    return [h.memory_key for h in out.results]


@contextlib.contextmanager
def _own_user(org: str, user: str, *namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a writer token narrowed to `user`'s rows."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=f"{user}@example.com",
            org=org,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
            read_scope="own_user",
            read_user_id=user,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def test_a_typed_search_reads_the_type_rows_of_its_own_user_alone() -> None:
    # Fails when an own_user token's search counts another user's type rows: bob typed
    # acme as an account, so alice's row naming acme would pass on bob's typing.
    from server.memory.app import after_write

    org = unique_org("search-type-users")
    ns = f"users-{uuid.uuid4().hex[:8]}"
    await _register(org, ns, "entity_type", "account")
    for user, key, value, types in (
        ("alice", "acme-renewal", "acme renews its support contract in May", None),
        ("bob", "acme-billing", "acme support contract billing goes to finance", "account"),
    ):
        await handle_memory_bulk_set(
            MemoryBulkSetInput(
                org=org,
                namespace=ns,
                agent=AGENT,
                user_id=user,
                entries=[
                    _BulkSetEntry(
                        memory_key=key,
                        value=value,
                        entities=["acme"],
                        entity_types={"acme": types} if types else None,
                    )
                ],
            ),
        )
    await after_write.drain()
    assert await _typed_rows(org, ns, 1) == 1
    query = "acme support contract"

    with _own_user(org, "alice", ns):
        assert await _search_keys(org, ns, query) == ["acme-renewal"]
        assert await _search_keys(org, ns, query, entity_type="account") == []
    with _own_user(org, "bob", ns):
        assert await _search_keys(org, ns, query, entity_type="account") == ["acme-billing"]
    # A read of the whole namespace counts every writer's type rows: bob's types acme for
    # both rows.
    assert sorted(await _search_keys(org, ns, query, entity_type="account")) == [
        "acme-billing",
        "acme-renewal",
    ]


async def test_a_name_typed_only_through_its_cluster_is_found_by_the_facts_reads_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the search widens its type set to identity clusters, or when the facts
    # reads stop typing a name by the votes of its cluster: the docs promise both.
    from server.memory.api.models_entity import EntityDecideInput
    from server.memory.app import after_write
    from server.memory.app.entity_decide import handle_entity_decide
    from server.settings import settings

    # A cluster not read within its slice leaves the names as written.
    monkeypatch.setattr(settings, "latency_budget_multiplier", 100.0)
    org = unique_org("search-type-cluster")
    ns = f"cluster-{uuid.uuid4().hex[:8]}"
    await _register(org, ns, "entity_type", "account")
    entries = [
        _BulkSetEntry(
            memory_key="typed",
            value="acme signed the support contract",
            entities=["acme"],
            entity_types={"acme": "account"},
        ),
        _BulkSetEntry(
            memory_key="alias",
            value="acme corp renews the support contract in May",
            entities=["acme corp"],
            relations=[("acme corp", "renews", "support contract")],
        ),
    ]
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=entries),
    )
    await after_write.drain()
    assert await _typed_rows(org, ns, 1) == 1
    anchored = FactsListInput(
        org=org, namespace=ns, subject="acme corp", subject_type="account", limit=10
    )
    assert (await handle_facts_list(anchored)).rows == []

    await handle_entity_decide(
        EntityDecideInput(
            org=org,
            namespace=ns,
            decision="same",
            entity="acme",
            other="acme corp",
            reason="one company",
            dry_run=False,
        )
    )
    query = "acme support contract"
    assert sorted(await _search_keys(org, ns, query)) == ["alias", "typed"]
    assert await _search_keys(org, ns, query, entity_type="account") == ["typed"]
    assert [(r.subject, r.subject_type) for r in (await handle_facts_list(anchored)).rows] == [
        ("acme corp", "account")
    ]
    related = await handle_facts_related(
        FactsRelatedInput(org=org, namespace=ns, entity="acme corp")
    )
    assert related.entity_type == "account"


async def test_an_entity_named_only_as_a_relation_end_is_not_searched() -> None:
    # Fails when the filter matches a type row of an entity the row names only as the end
    # of a relation, which its entities column does not hold.
    from server.core.ch import get_client
    from server.memory.app import after_write

    org = unique_org("search-type-ends")
    ns = f"ends-{uuid.uuid4().hex[:8]}"
    await _register(org, ns, "entity_type", "service")
    await _register(org, ns, "entity_type", "worker")
    entry = _BulkSetEntry(
        memory_key="deps",
        value="billing api depends on the ledger worker",
        entities=["billing api"],
        relations=[("billing api", "depends_on", "ledger")],
        entity_types={"billing api": "service", "ledger": "worker"},
    )
    await handle_memory_bulk_set(
        MemoryBulkSetInput(org=org, namespace=ns, agent=AGENT, entries=[entry]),
    )
    await after_write.drain()
    assert await _typed_rows(org, ns, 2) == 2
    stored = await get_client().query_one(
        "SELECT any(entities) AS entities FROM loom.memory_embeddings FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = 'deps'",
        params={"org": org, "ns": ns},
    )
    assert stored is not None and "ledger" not in stored["entities"]
    query = "billing api depends on the ledger worker"
    assert await _search_keys(org, ns, query, entity_type="service") == ["deps"]
    assert await _search_keys(org, ns, query, entity_type="worker") == []


async def test_all_mine_resolves_the_type_in_each_namespaces_tree() -> None:
    # Fails when a namespace whose tree names no such type is searched or left unnamed,
    # or when the search is refused while another namespace holds the type.
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import ValidationError
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import after_write
    from server.memory.app.search.handler import handle_memory_search_op
    from server.operations.base import Role

    org = unique_org("search-type-trees")
    sales, ops = (f"{name}-{uuid.uuid4().hex[:8]}" for name in ("sales", "ops"))
    await _register(org, sales, "entity_type", "account")
    await _register(org, ops, "entity_type", "ticket")
    value = "acme escalated the outage on the support line"
    for ns, types in ((sales, {"acme": "account"}), (ops, {"acme": "ticket"})):
        await handle_memory_bulk_set(
            MemoryBulkSetInput(
                org=org,
                namespace=ns,
                agent=AGENT,
                entries=[
                    _BulkSetEntry(
                        memory_key=f"{ns}-acme", value=value, entities=["acme"], entity_types=types
                    )
                ],
            ),
        )
    await after_write.drain()
    assert await _typed_rows(org, sales, 1) == await _typed_rows(org, ops, 1) == 1

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="mine@example.com",
            org=org,
            namespaces=(sales, ops),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )

    def asked(entity_type: str) -> MemorySearchInput:
        return MemorySearchInput(
            org=org,
            namespace=sales,
            agent=AGENT,
            query="acme outage",
            namespace_scope="all_mine",
            entity_type=entity_type,
            auto_touch=False,
        )

    try:
        out = await handle_memory_search_op(asked("account"))
        assert [h.memory_key for h in out.results] == [f"{sales}-acme"]
        assert out.type_check is not None and out.type_check.skipped == [ops]
        assert (
            f"entity_type: account is not an accepted entity type in {ops}; {ops} not searched"
            in (out.score_explanation)
        )
        with pytest.raises(ValidationError) as refused:
            await handle_memory_search_op(asked("vendor"))
        assert refused.value.extra["reason"] == "entity_type_unknown"
    finally:
        set_current_auth(before)

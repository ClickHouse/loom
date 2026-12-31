"""Each memory write answers `ontology_notes` on the verbs it used that the namespace's
vocabulary does not hold as written, and stores an alias under its verb's form, against
ClickHouse. Each test writes through the handlers in its own org."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from tests.integration._resources import unique_org

NS = "notes"
ALIAS = {
    "kind": "relation_verb",
    "name": "client_of",
    "reason": "alias",
    "stored_as": "customer_of",
    "text": "client_of is an alias of customer_of; stored as customer_of. Nothing to do.",
}
UNREGISTERED = {
    "kind": "relation_verb",
    "name": "renews_on",
    "reason": "unregistered",
    "text": "renews_on is not a relation in this namespace's vocabulary; the fact was stored "
    "as written. Nothing to do.",
}


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("notes")


@pytest.fixture(autouse=True)
def fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet gate of a register answered as upgraded: this process is no replica of a
    fleet."""
    from server.auth import machines

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)


@contextlib.contextmanager
def _admin(org: str) -> Iterator[None]:
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=org,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


async def _declare_customer_of(org: str) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    with _admin(org):
        await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=org,
                namespace=NS,
                kind="relation_verb",
                name="customer_of",
                aliases=["client_of"],
            )
        )


def _dumped(notes: list[Any]) -> list[dict[str, Any]]:
    return [n.model_dump(exclude_defaults=True) for n in notes]


async def _relations(ch: Any, org: str, key: str) -> list[str]:
    from server.memory.app import after_write

    await after_write.drain()
    rows = await ch.query_all(
        "SELECT DISTINCT relation FROM loom.entity_triple_memories"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " ORDER BY relation SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": NS, "key": key},
    )
    return [str(r["relation"]) for r in rows]


async def test_each_write_answers_the_notes_of_the_verbs_it_used(ch: Any, org: str) -> None:
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.api.models_crud import (
        MemorySetInput,
        MemoryUpdateByIdInput,
        MemoryUpdateInput,
    )
    from server.memory.app.bulk_set import handle_memory_bulk_set
    from server.memory.app.update import handle_memory_update, handle_memory_update_by_id
    from server.memory.app.write import handle_memory_set

    await _declare_customer_of(org)
    common = {"org": org, "namespace": NS, "agent": "bot"}
    written = await handle_memory_set(
        MemorySetInput(
            **common,
            memory_key="acme",
            value="Acme is a client of Bob.",
            relations=[("acme", "client_of", "bob"), ("acme", "customer of", "bob")],
        )
    )
    assert _dumped(written.ontology_notes) == [ALIAS]
    # Stored under the verb's own form, whichever spelling the write used.
    assert await _relations(ch, org, "acme") == ["custom_of"]

    updated = await handle_memory_update(
        MemoryUpdateInput(
            org=org,
            namespace=NS,
            agent="bot",
            memory_key="acme",
            value="Acme renews in May.",
            relations=[("acme", "renews_on", "may")],
        )
    )
    assert updated.updated and _dumped(updated.ontology_notes) == [UNREGISTERED]

    by_id = await handle_memory_update_by_id(
        MemoryUpdateByIdInput(
            org=org,
            memory_id=updated.memory_id,
            value="Acme is a client of Carol.",
            relations=[("acme", "client_of", "carol")],
        )
    )
    assert by_id.updated and _dumped(by_id.ontology_notes) == [ALIAS]

    bulk = await handle_memory_bulk_set(
        MemoryBulkSetInput(
            **common,
            entries=[
                _BulkSetEntry(
                    memory_key="globex",
                    value="Globex renews in June.",
                    relations=[("globex", "renews_on", "june")],
                ),
                _BulkSetEntry(memory_key="tea", value="User drinks green tea."),
            ],
        )
    )
    assert [_dumped(r.ontology_notes) for r in bulk.written] == [[UNREGISTERED], []]


async def test_a_pin_answers_the_notes_of_the_verbs_it_used(ch: Any, org: str) -> None:
    """`memory.pin` is `memory.set` with `pinned`, and answers as it does."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.handlers import handle_memory_pin

    await _declare_customer_of(org)
    pinned = await handle_memory_pin(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="bot",
            memory_key="acme",
            value="Acme is a client of Bob.",
            relations=[("acme", "client_of", "bob")],
        )
    )
    assert pinned.pinned and _dumped(pinned.ontology_notes) == [ALIAS]
    assert await _relations(ch, org, "acme") == ["custom_of"]


async def test_a_namespace_with_no_vocabulary_answers_no_notes(ch: Any, org: str) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="bot",
            memory_key="acme",
            value="Acme renews in May.",
            relations=[("acme", "renews_on", "may")],
        )
    )
    assert out.ontology_notes == []
    # Left out of the answer, which reads as it did before notes.
    assert "ontology_notes" not in out.model_dump()
    assert await _relations(ch, org, "acme") == ["renew_on"]


async def test_a_write_that_states_no_fact_answers_no_notes(ch: Any, org: str) -> None:
    """A note says what was stored: a dry run, a 'high' row (whose text gives the graph
    nothing) and a bulk entry that wrote no row answer none; a merge into the writer's
    own row states its relations there and answers them."""
    from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
    from server.memory.api.models_crud import MemorySetInput, MemoryUpdateInput
    from server.memory.app.bulk_set import handle_memory_bulk_set
    from server.memory.app.update import handle_memory_update
    from server.memory.app.write import handle_memory_set

    await _declare_customer_of(org)
    common = {"org": org, "namespace": NS, "agent": "bot"}
    aliased = [("acme", "client_of", "bob")]
    value = "Acme is a client of Bob."

    dry = await handle_memory_set(
        MemorySetInput(**common, memory_key="dry", value=value, relations=aliased, dry_run=True)
    )
    assert dry.dry_run and dry.ontology_notes == []

    high = await handle_memory_set(
        MemorySetInput(
            **common, memory_key="high", value=value, relations=aliased, sensitivity="high"
        )
    )
    assert high.memory_id and high.ontology_notes == []
    assert await _relations(ch, org, "high") == []
    revised = await handle_memory_update(
        MemoryUpdateInput(
            **common, memory_key="high", value="Acme is a client of Carol.", relations=aliased
        )
    )
    assert revised.updated and revised.ontology_notes == []

    first = await handle_memory_set(
        MemorySetInput(**common, memory_key="acme", value=value, relations=aliased)
    )
    assert _dumped(first.ontology_notes) == [ALIAS]
    merged = await handle_memory_set(
        MemorySetInput(**common, memory_key="acme_again", value=value, relations=aliased)
    )
    assert merged.conflict_verdict == "merge" and merged.merged_into_key == "acme"
    assert _dumped(merged.ontology_notes) == [ALIAS]

    entry = _BulkSetEntry(
        memory_key="globex",
        value="Globex is a client of Bob.",
        relations=[("globex", "client_of", "bob")],
    )
    bulk = MemoryBulkSetInput(**common, entries=[entry])
    dry_bulk = await handle_memory_bulk_set(bulk, dry_run=True)
    assert [r.ontology_notes for r in dry_bulk.written] == [[]]
    stored = await handle_memory_bulk_set(bulk)
    assert [_dumped(r.ontology_notes) for r in stored.written] == [[ALIAS]]
    # The same entry again writes no row: unchanged, so no note.
    again = await handle_memory_bulk_set(bulk)
    assert [r.ontology_notes for r in again.written] == [[]]

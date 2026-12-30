"""Facts reads in a namespace that registers relation verbs, against ClickHouse: each fact
is served under the registered name, a fact stored under the inverse is read the other way
round and merged with the same fact stored as stated, and an alias reads as its name, with
and without the support test. Each test writes through the handlers in its own org."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from server.memory.domain.graph_relink import Cursor
from tests.integration._resources import unique_org

NS = "names"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("names")


@pytest.fixture(params=[False, True], ids=["unswept", "swept"])
def support(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[bool]:
    """The relink worker's cursor as this process reads it: none, or one finished sweep
    that keyed links, so each read applies the support test."""
    from server.memory.app import graph_support
    from server.workers import status_store

    cursor = [Cursor(1, keyed=1).text()] if request.param else []

    async def cursor_rows(worker: str, **_: Any) -> list[str]:
        return cursor

    monkeypatch.setattr(status_store, "read_resume_cursors", cursor_rows)
    monkeypatch.setattr(graph_support, "_REFRESH_SECONDS", 0.0)
    graph_support.forget()
    yield bool(request.param)
    graph_support.forget()


@pytest.fixture(autouse=True)
def fresh(ch: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A fresh walk memo, and the fleet gates of a register answered as upgraded."""
    from server.auth import machines
    from server.memory.app import facts, graph_write_marks

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    graph_write_marks._reset_for_tests()
    facts.reset_traverse_cache()
    yield
    facts.reset_traverse_cache()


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


async def _relation(org: str, name: str, **fields: Any) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    with _admin(org):
        await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=org, namespace=NS, kind="relation_verb", name=name, **fields
            )
        )


async def _states(org: str, key: str, *facts: tuple[str, str, str]) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    value = "; ".join(" ".join(f) for f in facts)
    await handle_memory_set(
        MemorySetInput(
            org=org, namespace=NS, agent="bot", memory_key=key, value=value, relations=list(facts)
        )
    )
    await after_write.drain()


async def _list(org: str, **ask: Any) -> list[tuple[Any, ...]]:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app.facts import handle_facts_list

    out = await handle_facts_list(FactsListInput(org=org, namespace=NS, **ask))
    return [
        (r.subject, r.relation, r.object, r.co_occur, r.via_inverse, r.read_from) for r in out.rows
    ]


async def test_a_fact_stored_both_ways_is_one_fact_under_its_name(org: str, support: bool) -> None:
    # Fails when a read serves a stored stem (`own`, `own_by`), serves `acme owned_by bob`
    # beside `bob owns acme` as a second fact, or misses a half under the support test.
    await _relation(org, "owns", inverse="owned_by")
    await _states(org, "deeds/bob", ("bob", "owns", "acme"))
    await _states(org, "deeds/acme", ("acme", "owned_by", "bob"))

    one = [("bob", "owns", "acme", 2, True, "owned_by")]
    assert await _list(org) == one
    assert await _list(org, entity="acme") == one
    # A pair reads the facts stored with its subject first, each served under the name:
    # the dashboard reads both pairs of an edge and merges them.
    assert await _list(org, subject="bob", object="acme") == [
        ("bob", "owns", "acme", 1, False, None)
    ]
    assert await _list(org, subject="acme", object="bob") == [
        ("bob", "owns", "acme", 1, True, "owned_by")
    ]
    # One end alone stays on its side, under the name that reads from it.
    assert await _list(org, subject="acme") == [("acme", "owned_by", "bob", 1, False, None)]
    assert await _list(org, subject="bob") == [("bob", "owns", "acme", 1, False, None)]
    # A relation asked reads both halves in the orientation asked.
    assert await _list(org, relation="owned_by", subject="acme") == [
        ("acme", "owned_by", "bob", 2, True, "owns")
    ]
    assert await _list(org, relation="owns", object="acme") == one
    assert await _list(org, relation="owns") == one
    # `min_co_occur` tests the merged count of a list asked for a relation, and each stored
    # row's count of one that is not.
    assert await _list(org, relation="owns", min_co_occur=2) == one
    assert await _list(org, min_co_occur=2) == []

    from server.memory.api.models_facts import FactsListInput, FactsRelatedInput
    from server.memory.app.facts import handle_facts_list, handle_facts_related

    sourced = await handle_facts_list(
        FactsListInput(org=org, namespace=NS, relation="owns", include_sources=True)
    )
    (row,) = sourced.rows
    assert sorted(row.source_keys) == ["deeds/acme", "deeds/bob"]
    related = await handle_facts_related(FactsRelatedInput(org=org, namespace=NS, entity="acme"))
    assert [(n.entity, n.role, n.co_occur) for n in related.related] == [("bob", "subject", 2)]


async def test_a_walk_serves_each_edge_under_the_name_asked(org: str, support: bool) -> None:
    from server.memory.api.models_facts import FactsPathInput, FactsTraverseInput
    from server.memory.app.facts import handle_facts_path, handle_facts_traverse

    await _relation(org, "owns", inverse="owned_by")
    await _states(org, "deeds/bob", ("bob", "owns", "acme"))
    await _states(org, "deeds/acme", ("acme", "owned_by", "bob"))

    def edges(out: Any) -> list[tuple[Any, ...]]:
        return [
            (n.entity, n.via_relation, n.via_direction, n.via_co_occur, n.via_inverse, n.read_from)
            for n in out.nodes
            if n.hop
        ]

    owns = await handle_facts_traverse(
        FactsTraverseInput(org=org, namespace=NS, seed_entity="acme", relations=["owns"])
    )
    assert edges(owns) == [("bob", "owns", "in", 2, True, "owned_by")]
    labeled = await handle_facts_traverse(
        FactsTraverseInput(org=org, namespace=NS, seed_entity="acme", labeled=True)
    )
    assert edges(labeled) == edges(owns)
    owned_by = await handle_facts_traverse(
        FactsTraverseInput(org=org, namespace=NS, seed_entity="acme", relations=["owned_by"])
    )
    assert edges(owned_by) == [("bob", "owned_by", "out", 2, True, "owns")]
    path = await handle_facts_path(
        FactsPathInput(org=org, namespace=NS, entity_a="acme", entity_b="bob", relations=["owns"])
    )
    assert [(e.relation, e.direction, e.co_occur, e.via_inverse) for e in path.edges] == [
        ("owns", "in", 2, True)
    ]


async def test_an_alias_reads_as_its_name(org: str, support: bool) -> None:
    # Fails when `client_of` and `customer_of` read apart, or an alias row is served under
    # its stored form. A write after the alias is registered stores the verb's name, so the
    # alias row is one written before it.
    await _states(org, "accounts/ann", ("ann", "client_of", "acme"))
    await _relation(org, "customer_of", aliases=["client_of"])
    await _states(org, "accounts/bob", ("bob", "customer_of", "acme"))

    both = [
        ("ann", "customer_of", "acme", 1, False, None),
        ("bob", "customer_of", "acme", 1, False, None),
    ]
    assert sorted(await _list(org, relation="customer_of")) == both
    assert sorted(await _list(org, relation="client_of")) == both
    assert sorted(await _list(org, object="acme")) == both

    from server.memory.api.models_facts import FactsListInput
    from server.memory.app.facts import handle_facts_list

    out = await handle_facts_list(FactsListInput(org=org, namespace=NS, subject="ann"))
    assert [r.relation_stored for r in out.rows] == ["client_of"]
    assert (
        "relation_stored"
        not in (
            await handle_facts_list(FactsListInput(org=org, namespace=NS, subject="bob"))
        ).model_dump()["rows"][0]
    )


async def test_a_verb_that_is_its_own_inverse_reads_from_the_end_asked(
    org: str, support: bool
) -> None:
    # Fails when a pair read of a verb that is its own inverse reads its facts as stated
    # only, and so misses `bob married_to ann`, which `subject=ann` lists, or when a fact
    # both halves read (one entity at both ends) is counted once from each.
    await _relation(org, "married_to", inverse="married_to")
    await _states(org, "people/bob", ("bob", "married_to", "ann"))
    await _states(org, "people/cy", ("cy", "married_to", "cy"))

    from_ann = [("ann", "married_to", "bob", 1, True, "married_to")]
    assert await _list(org, relation="married_to", subject="ann") == from_ann
    assert await _list(org, relation="married_to", subject="ann", object="bob") == from_ann
    assert await _list(org, relation="married_to", subject="bob", object="ann") == [
        ("bob", "married_to", "ann", 1, False, None)
    ]
    one = [("cy", "married_to", "cy", 1, False, None)]
    assert await _list(org, relation="married_to", subject="cy") == one
    assert await _list(org, relation="married_to", subject="cy", object="cy") == one

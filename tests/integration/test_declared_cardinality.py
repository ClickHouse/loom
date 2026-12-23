"""A relation the namespace declares single-valued closes the older value on write, against
ClickHouse, for its name and its aliases in the form the triple writer stores them. Each
test writes through the handlers in its own org."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import pytest

from tests.integration._resources import unique_org

NS = "cardinality"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
def org() -> str:
    return unique_org("cardinality")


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


async def _declare(org: str, name: str, **fields: Any) -> None:
    from server.identity.api.models_namespace_catalog import NamespaceRegisterOntologyInput
    from server.identity.app.namespace_ontology import handle_namespace_register_ontology

    with _admin(org):
        await handle_namespace_register_ontology(
            NamespaceRegisterOntologyInput(
                org=org, namespace=NS, kind="relation_verb", name=name, **fields
            )
        )


async def _states(org: str, key: str, fact: tuple[str, str, str]) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import after_write
    from server.memory.app.write import handle_memory_set

    await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="bot",
            memory_key=key,
            value=" ".join(fact),
            relations=[fact],
        )
    )
    await after_write.drain()


async def _open(ch: Any, org: str, subject: str, closed: str) -> dict[tuple[str, str], bool]:
    """{(relation, object): open} of `subject`'s facts. The graph closes facts with
    mutations: poll up to ten seconds for `closed` to be closed."""
    got: dict[tuple[str, str], bool] = {}
    for _ in range(50):
        rows = await ch.query_all(
            "SELECT relation, object, countIf(valid_to IS NULL) > 0 AS open"
            " FROM loom.entity_triples"
            " WHERE org = {org:String} AND namespace = {ns:String} AND subject = {s:String}"
            " GROUP BY relation, object"
            " SETTINGS select_sequential_consistency = 1, apply_mutations_on_fly = 1",
            params={"org": org, "ns": NS, "s": subject},
        )
        got = {(str(r["relation"]), str(r["object"])): bool(r["open"]) for r in rows}
        if not any(is_open for (_r, o), is_open in got.items() if o == closed):
            break
        await asyncio.sleep(0.2)
    return got


async def test_a_declared_one_closes_the_older_value_for_its_name_and_alias(
    ch: Any, org: str
) -> None:
    # Fails when the declaration is probed with the stored verb stemmed again (`found_by`
    # read as `find_by`), or an alias is left out of the declared verbs.
    await _declare(org, "founded_by", cardinality="one", aliases=["started_by"])

    await _states(org, "acme/1", ("acme", "founded_by", "alice"))
    await _states(org, "acme/2", ("acme", "founded_by", "bob"))
    assert await _open(ch, org, "acme", closed="alice") == {
        ("found_by", "alice"): False,
        ("found_by", "bob"): True,
    }

    await _states(org, "globex/1", ("globex", "started_by", "cara"))
    await _states(org, "globex/2", ("globex", "started_by", "dan"))
    assert await _open(ch, org, "globex", closed="cara") == {
        ("start_by", "cara"): False,
        ("start_by", "dan"): True,
    }


async def test_an_undeclared_relation_keeps_every_value_open(ch: Any, org: str) -> None:
    # Fails when the declaration of one verb leaks to another the seed list leaves
    # many-valued.
    await _declare(org, "founded_by", cardinality="one")

    await _states(org, "acme/1", ("acme", "funded_by", "alice"))
    await _states(org, "acme/2", ("acme", "funded_by", "bob"))
    assert await _open(ch, org, "acme", closed="") == {
        ("fund_by", "alice"): True,
        ("fund_by", "bob"): True,
    }

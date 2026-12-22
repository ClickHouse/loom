"""Entity records on the real schema, in this process: a write reads back whole, with the
alias rows its records own in both alias tables; FINAL serves a record's newest version
and keeps its first sighting; the key read serves every record of a batch past one
resolution's addresses; the key read takes the sort key, the match-key read its bloom
index and the alias read its key prefix; and a namespace erasure leaves no record.

A defect these fail on: a bind the server refuses (the `UInt64` alias keys), a record row
missing a column or carrying a value in clear, an alias row in one table only, an older
version served after a newer one, a key read cut short, a full scan where an index should
prune, and a record an erasure leaves.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash
from server.core.keyed_hash import contains_contact
from server.erasure.store import steps_memory
from server.knowledge.app import item_links_write
from server.knowledge.domain.addresses import key as alias_key
from server.knowledge.store import item_links as link_store
from server.memory.app import entity_records
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec, record_input
from server.memory.domain.provenance import cli_actor
from server.memory.store import entity_records as store
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["title"],
    match_keys=[MatchKeySpec(name="ticket")],
    identity_attributes=["tier"],
)
ORIGIN = "catalog:inventory/services"
ACTOR = cli_actor("entity-import")  # a pipeline's own actor


@pytest.fixture
def writable(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fleet's and the link writers' gates open (their own tests check them) and a
    test entity hash key, so no case draws the deployment's."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def register_kind(ch_client: Any, org: str, *namespaces: str, spec: EntitySpec = SERVICE) -> None:
    """`service` as an accepted entity kind of each of `namespaces`."""
    ch_client.insert(
        "loom.namespace_ontology",
        [
            [org, ns, "entity_type", "service", "accepted", spec.model_dump_json()]
            for ns in namespaces
        ],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


async def put(org: str, ns: str, *records: Any, origin: str = ORIGIN) -> Any:
    return await entity_records.put_records(
        org, ns, "service", origin, list(records), actor=ACTOR, source_class="external"
    )


def service(org: str, key: str, **fields: Any) -> Any:
    return record_input(org, "service", SERVICE, key=key, **fields)


def rows(ch_client: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    return list(ch_client.query(sql, parameters=params).named_results())


@pytest.mark.usefixtures("writable")
async def test_a_write_reads_back_whole_with_its_aliases_in_both_tables(ch_client: Any) -> None:
    org, ns = unique_org("entity-records"), "eng"
    register_kind(ch_client, org, ns)
    record = service(
        org,
        "billing",
        names=["Billing", "ops@example.com"],
        aliases=["entity:service/payments"],
        match_values={"ticket": ["BILL"]},
        attributes={"tier": "1"},
    )
    async with _in_process.stores():
        out = await put(org, ns, record)
    assert (out.written, out.dropped) == (1, {"contact": 1})
    [row] = rows(
        ch_client, "SELECT * FROM loom.entity_records FINAL WHERE org = {org:String}", org=org
    )
    assert {
        k: row[k] for k in store.COLUMNS if k not in ("first_seen", "last_seen", "version")
    } == {
        "org": org,
        "namespace": ns,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": ACTOR,
        "source_class": "external",
        "kind": "service",
        "key": "billing",
        "origin": ORIGIN,
        "partition": "",
        "names": ["Billing"],
        "name_keys": list(record.name_keys),
        "aliases": ["entity:service/payments"],
        "match_keys": list(record.match_keys),
        "person_keys": [],
        "attributes": {"tier": "1"},
        "state": "live",
        "retired_at": None,
        "digest": row["digest"],
    }
    assert row["first_seen"] == row["last_seen"] and row["version"] > 0 and len(row["digest"]) == 16
    assert not contains_contact(repr(row)) and "BILL" not in "".join(row["match_keys"])
    wanted = {
        ("entity:service/payments", "external_key"),
        ("entity:service/BILL", "lookup_form"),
    }
    for table in ("loom.address_aliases", "loom.address_alias_owners"):
        held = rows(
            ch_client,
            "SELECT alias_address, canonical_address, owner_uri, toString(reason) AS reason "
            f"FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND removed = 0",
            org=org,
            ns=ns,
        )
        assert {(r["alias_address"], r["reason"]) for r in held} == wanted, table
        assert {(r["canonical_address"], r["owner_uri"]) for r in held} == {
            ("entity:service/billing", "entity:service/billing")
        }, table


@pytest.mark.usefixtures("writable")
async def test_final_serves_the_newest_version_and_the_key_read_serves_every_record(
    ch_client: Any,
) -> None:
    org, ns = unique_org("entity-records"), "eng"
    register_kind(ch_client, org, ns)
    keys = [f"svc-{i:03}" for i in range(600)]
    async with _in_process.stores():
        await put(org, ns, *(service(org, k) for k in keys))
        [before] = await store.by_keys(org, [ns], "service", ["svc-000"], history_days=30)
        await put(org, ns, service(org, "svc-000", names=["Billing v2"]))
        got = await store.by_keys(org, [ns, "ops"], "service", keys, history_days=30)
    assert sorted(r.key for r in got) == keys
    [newest] = [r for r in got if r.key == "svc-000"]
    assert (before.names, newest.names) == ((), ("Billing v2",))
    assert newest.first_seen == before.first_seen and newest.version > before.version
    [count] = rows(
        ch_client,
        "SELECT count() AS n FROM loom.entity_records WHERE org = {org:String} AND key = 'svc-000'",
        org=org,
    )
    assert count["n"] in (1, 2)  # two versions until a merge collapses them


@pytest.mark.usefixtures("writable")
async def test_the_key_match_key_and_alias_reads_take_their_indexes(ch_client: Any) -> None:
    org, ns = unique_org("entity-records"), "eng"
    register_kind(ch_client, org, ns)
    held = [service(org, f"svc-{i:02}", match_values={"ticket": [f"T{i % 3}"]}) for i in range(9)]
    async with _in_process.stores():
        await put(org, ns, *held)
        holders = await store.by_match_keys(
            org, [ns], "service", list(held[0].match_keys), history_days=30, limit=2
        )
    [(at, two)] = holders.items()
    assert at == (ns, held[0].match_keys[0]) and [r.key for r in two] == ["svc-00", "svc-03"]

    def explain(sql: str, **params: Any) -> str:
        return "\n".join(
            str(r[0])
            for r in ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params).result_rows
        )

    plan = explain(
        store._BY_MATCH_KEYS,
        org=org,
        nss=[ns],
        kind="service",
        mks=list(held[0].match_keys),
        history_days=30,
        limit=2,
    )
    assert "idx_match_keys" in plan, plan
    plan = explain(
        store._BY_KEYS,
        org=org,
        nss=[ns],
        kind="service",
        keys=["svc-00"],
        history_days=30,
        limit=1,
    )
    primary = plan.split("PrimaryKey", 1)[1].split("Granules", 1)[0]
    assert "namespace" in primary and "kind" in primary, plan
    plan = explain(
        link_store.ENTITY_ALIASES_BY_KEY,
        org=org,
        keys=[alias_key(org, "entity:service/T0")],
        readable=[ns],
    )
    primary = plan.split("PrimaryKey", 1)[1].split("Granules", 1)[0]
    assert "alias_key" in primary and "namespace" in primary, plan


@pytest.mark.usefixtures("writable")
async def test_a_namespace_erasure_leaves_no_record(ch_client: Any) -> None:
    org, ns = unique_org("entity-records"), "eng"
    register_kind(ch_client, org, ns, "ops")
    async with _in_process.stores():
        await put(org, ns, service(org, "billing"), service(org, "search"))
        await put(org, "ops", service(org, "billing"))
        await steps_memory.delete_entity_records_by_namespace(org, ns)
    left = rows(
        ch_client,
        "SELECT namespace, count() AS n FROM loom.entity_records WHERE org = {org:String} "
        "GROUP BY namespace",
        org=org,
    )
    assert left == [{"namespace": "ops", "n": 1}]

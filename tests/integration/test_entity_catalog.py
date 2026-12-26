# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Entity catalogues on the test's own ClickHouse, through the real router and the catalogue
worker's pass in this process. `live_catalogue_stub` is a live source whose operation
answers 40 columns of 6 instances in 3 regions, declared in its spec as the catalogue of the
entity kind `instance`, whose next runs a test can script to fail.

A pending spec's catalogue does not run and reads `awaiting_approval`, then `first_run`
once approved; a run writes the kind's records into the source's namespace from the
declared columns alone; two failed runs in a row leave the catalogue `stale` with every
record as it was, and the next accepted run `fresh`; a spec whose catalogue stores an
attribute the kind does not hold as identity, or runs an operation with an audience, is
refused with nothing stored; a record carries its kind's live binding as a call the
caller's own `live.query` runs, which stores nothing; and a commit of a full catalogue ends
inside the part of its state lease's block left past its wait for the kind's lease.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    host,
    live_targets,
    post,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS, NAME, KIND, OPERATION = "fleet", "inventory", "instance", "instances"
# The columns a catalogue declares, and 36 more it never copies: 40 in all.
DECLARED = ("id", "name", "region", "tier")
COLUMNS = (*DECLARED, *(f"extra_{i:02d}" for i in range(36)))
# Every cell of an undeclared column holds this text, so a scan finds any copy of one.
SENTINEL = "zq-sentinel"
# Each instance's key and region: 3 regions, the catalogue's partitions.
INSTANCES = (
    ("abc", "east"),
    ("api-1", "east"),
    ("api-2", "north"),
    ("db-1", "north"),
    ("db-2", "west"),
    ("web-1", "west"),
)
DECLARATION: dict[str, Any] = {
    "operation": OPERATION,
    "entity_kind": KIND,
    "columns": {"key": "id", "names": ["name"], "attributes": {"tier": "tier"}},
    "partition_column": "region",
    "identity_attributes": ["tier"],
}


def _string_columns(names: tuple[str, ...]) -> list[dict[str, str]]:
    return [{"name": c, "type": "String"} for c in names]


def spec(*catalogues: dict[str, Any]) -> dict[str, Any]:
    """The source's spec: the catalogue's operation, one that reads an instance by its
    key, which the kind's live binding names, and `catalogues`."""
    return {
        "description": "Instances of the example fleet, one row per instance.",
        "operations": [
            {
                "id": OPERATION,
                "title": "Instances",
                "description": "Every instance of the fleet with its region and tier.",
                "sql": f"SELECT {', '.join(COLUMNS)} FROM instances ORDER BY id",
                "params": [],
                "columns": _string_columns(COLUMNS),
                "golden_params": {},
            },
            {
                "id": "instance",
                "kind": "get",
                "title": "One instance",
                "description": "The instance with an id, with its region and tier.",
                "sql": "SELECT id, name, region, tier FROM instances WHERE id = {id:String}",
                "params": [
                    {
                        "name": "id",
                        "type": "string",
                        "required": True,
                        "max_length": 64,
                        "description": "The instance's id.",
                    }
                ],
                "columns": _string_columns(DECLARED),
                "golden_params": {"id": "abc"},
            },
        ],
        "catalogues": list(catalogues),
    }


@dataclasses.dataclass
class CatalogueStub:
    """A live source of `NS` whose spec declares the catalogue `DECLARATION`, set and not
    yet approved, and the kind `instance` registered with its live binding."""

    client: Any
    ch: Any
    org: str
    admin: str
    viewer: str
    digest: str
    # The leg states the next runs answer in place of the operation's rows, first first.
    failures: list[str] = dataclasses.field(default_factory=list)

    @property
    def where(self) -> dict[str, str]:
        return {"org": self.org, "namespace": NS, "name": NAME}

    async def approve(self) -> None:
        from server.core import background

        approved = await post(
            self.client, self.admin, "live.source.approve", {**self.where, "digest": self.digest}
        )
        assert approved.status_code == 200, approved.text[:800]
        assert approved.json()["check_state"] == "ready", approved.text[:800]
        assert await background.drain_task_sets(timeout_s=30)

    async def run(self) -> None:
        """One pass of the catalogue worker, over this org's catalogues alone."""
        from server.core.ch import own_write_reads
        from server.knowledge.workers import entity_catalog as worker

        with own_write_reads():
            await worker.run_pass()

    async def cards(self, bearer: str | None = None) -> list[dict[str, Any]]:
        listed = await post(
            self.client,
            bearer or self.admin,
            "live.source.list",
            {"org": self.org, "namespace": NS},
        )
        assert listed.status_code == 200, listed.text[:800]
        [row] = [r for r in listed.json()["sources"] if r["name"] == NAME]
        return list(row["catalogues"])

    def records(self) -> list[dict[str, Any]]:
        return list(
            self.ch.query(
                "SELECT * FROM loom.entity_records FINAL WHERE org = {org:String} ORDER BY key",
                parameters={"org": self.org},
            ).named_results()
        )


def _instances(targets: LiveTargets) -> str:
    """The run database's table of instances: 40 String columns, the undeclared ones
    holding `SENTINEL`."""
    table = f"{targets.database}.instances"
    targets.ch.command(
        f"CREATE TABLE {table} ({', '.join(f'{c} String' for c in COLUMNS)}) "
        "ENGINE = MergeTree ORDER BY id"
    )
    extra = len(COLUMNS) - len(DECLARED)
    rows = ", ".join(
        "("
        + ", ".join(
            f"'{v}'" for v in (key, f"Instance {key}", region, "1", *[f"{SENTINEL}-{key}"] * extra)
        )
        + ")"
        for key, region in INSTANCES
    )
    targets.ch.command(f"INSERT INTO {table} VALUES {rows}")
    return table


def _scoped(monkeypatch: pytest.MonkeyPatch, org: str) -> None:
    """The worker's pass reads this org's declarations and states alone: other tests'
    catalogues on the same store are theirs."""
    from server.knowledge.domain.entity_catalog import Declarations
    from server.knowledge.workers import entity_catalog as worker

    declared, stored = worker.catalogues.declarations, worker.entity_catalog_state.read_all

    async def declarations() -> Declarations:
        found = await declared()
        return Declarations([r for r in found.refs if r.org == org], found.complete)

    async def read_all(**kw: Any) -> tuple[dict[tuple[str, str, str], Any], bool]:
        states, whole = await stored(**kw)
        return {k: v for k, v in states.items() if k[0] == org}, whole

    monkeypatch.setattr(worker.catalogues, "declarations", declarations)
    monkeypatch.setattr(worker.entity_catalog_state, "read_all", read_all)


def _scripted(monkeypatch: pytest.MonkeyPatch, stub: CatalogueStub) -> None:
    """A run answers the next state of `stub.failures`, with no rows, while any is left."""
    from server.live.app import broker

    real = broker.run_service

    async def run_service(*args: Any, **kw: Any) -> Any:
        result = await real(*args, **kw)
        if stub.failures:
            return dataclasses.replace(result, state=stub.failures.pop(0), table=None, rows=0)
        return result

    monkeypatch.setattr(broker, "run_service", run_service)


@pytest_asyncio.fixture
async def live_catalogue_stub(
    monkeypatch: pytest.MonkeyPatch,
    live_targets: LiveTargets,
    mint_test_token: Any,
    ch_client: Any,
) -> AsyncIterator[CatalogueStub]:
    from server.core import keyed_hash
    from server.knowledge.app import item_links_write
    from server.memory.domain.entity_kinds import EntitySpec, LiveBinding
    from server.settings import settings

    async def opened(*_: Any) -> bool:
        return True

    # The record writers' gates are their own tests'; a test key keeps the deployment's out.
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    org = unique_org("entity-catalog")
    kind = EntitySpec(
        key_pattern="[a-z][a-z0-9-]{1,62}",
        names=["name"],
        identity_attributes=["tier"],
        live=LiveBinding(registration=NAME, operation="instance", key_param="id"),
    )
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, NS, "entity_type", KIND, "accepted", kind.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    table = _instances(live_targets)
    user = live_targets.user("catalogue", grants=["GRANT SELECT ON {db}.instances TO {user}"])
    _scoped(monkeypatch, org)
    async with _in_process.served(monkeypatch, live_hosts=host()) as client:
        admin = token(mint_test_token, org, NS, "admin")
        where = {"org": org, "namespace": NS, "name": NAME}
        added = await post(
            client,
            admin,
            "live.source.add",
            {**where, **user, "objects": [*user["objects"], table]},
        )
        assert added.status_code == 200, added.text[:800]
        stored = await post(
            client, admin, "live.source.set_spec", {**where, "spec": spec(DECLARATION)}
        )
        assert stored.status_code == 200, stored.text[:800]
        [change] = stored.json()["catalogue_changes"]
        assert (change["operation"], change["change"]) == (OPERATION, "added")
        stub = CatalogueStub(
            client,
            ch_client,
            org,
            admin,
            token(mint_test_token, org, NS, "viewer"),
            stored.json()["digest"],
        )
        _scripted(monkeypatch, stub)
        # Every pass finds an attempted catalogue due again: the refresh is the test's.
        monkeypatch.setattr(settings, "knowledge_entity_catalog_refresh_s", 0)
        yield stub


async def test_an_approved_catalogue_writes_the_declared_columns_alone(
    live_catalogue_stub: CatalogueStub,
) -> None:
    """Fails when a pending spec's catalogue runs, a run copies a cell of a column the
    declaration does not name, or a record lands outside the source's namespace or under
    another actor than the catalogue's."""
    stub = live_catalogue_stub
    await stub.run()
    assert stub.records() == []
    [card] = await stub.cards()
    assert (card["operation"], card["state"]) == (OPERATION, "awaiting_approval")

    await stub.approve()
    assert [c["state"] for c in await stub.cards()] == ["first_run"]
    await stub.run()
    records = stub.records()
    assert [r["key"] for r in records] == [key for key, _ in INSTANCES]
    assert {r["namespace"] for r in records} == {NS}
    assert {(r["actor"], r["source_class"], r["origin"]) for r in records} == {
        ("process:entity-catalog", "imported", f"catalog:{NAME}/{OPERATION}")
    }
    assert {k for r in records for k in r["attributes"]} == {"tier"}
    assert {r["partition"] for r in records} == {"east", "north", "west"}
    assert records[0]["names"] == ["Instance abc"]
    held = [
        *records,
        *stub.ch.query(
            "SELECT * FROM loom.address_aliases FINAL WHERE org = {org:String}",
            parameters={"org": stub.org},
        ).named_results(),
        *stub.ch.query(
            "SELECT * FROM loom.code_index_state FINAL WHERE org = {org:String}",
            parameters={"org": stub.org},
        ).named_results(),
    ]
    assert SENTINEL not in repr(held)
    [card] = await stub.cards()
    assert (card["state"], card["rows"], card["failures"]) == ("fresh", len(INSTANCES), 0)
    assert [(p["name"], p["rows"]) for p in card["partitions"]] == [
        ("east", 2),
        ("north", 2),
        ("west", 2),
    ]
    # The live call kept only the declared columns, so a run leaves nothing out.
    assert card["dropped"] == {}
    # A viewer sees the state and counts, never what the catalogue reads.
    [seen] = await stub.cards(stub.viewer)
    assert (seen["state"], seen["rows"], seen["columns"], seen["partitions"]) == (
        "fresh",
        len(INSTANCES),
        None,
        [],
    )


async def test_two_failed_runs_leave_the_catalogue_stale_and_every_record_as_it_was(
    live_catalogue_stub: CatalogueStub,
) -> None:
    """Fails when a failed run changes a record, or two in a row leave the catalogue
    `fresh`, or the next accepted run leaves it `stale`."""
    stub = live_catalogue_stub
    await stub.approve()
    await stub.run()
    before = {(r["key"], r["version"]) for r in stub.records()}
    assert len(before) == len(INSTANCES)

    stub.failures = ["unavailable", "rate_limited"]
    await stub.run()
    [card] = await stub.cards()
    assert (card["state"], card["failures"], card["last_error"]) == ("fresh", 1, "unavailable")
    await stub.run()
    [card] = await stub.cards()
    assert (card["state"], card["failures"], card["last_error"]) == ("stale", 2, "rate_limited")
    assert card["last_error_text"].startswith("The registration's live budget")
    assert card["rows"] == len(INSTANCES)
    assert {(r["key"], r["version"]) for r in stub.records()} == before

    await stub.run()
    [card] = await stub.cards()
    assert (card["state"], card["failures"], card["last_error"]) == ("fresh", 0, "")
    # An unchanged record is left as it is.
    assert {(r["key"], r["version"]) for r in stub.records()} == before


async def test_a_catalogue_the_kind_or_the_operation_does_not_admit_is_refused(
    live_catalogue_stub: CatalogueStub,
) -> None:
    """Fails when a spec is stored whose catalogue would store an attribute the kind does
    not hold as identity, or copy an operation's rows past its audience."""
    stub = live_catalogue_stub
    unheld = {
        **DECLARATION,
        "columns": {"key": "id", "attributes": {"tier": "tier", "owner": "name"}},
        "identity_attributes": ["tier", "owner"],
    }
    restricted = spec(DECLARATION)
    restricted["operations"][0]["audience"] = ["role:admin"]
    for raw, reason in (
        (spec(unheld), "catalogue_attribute_not_identity"),
        (restricted, "catalogue_operation_audience"),
    ):
        refused = await post(
            stub.client, stub.admin, "live.source.set_spec", {**stub.where, "spec": raw}
        )
        assert refused.status_code == 422, refused.text[:800]
        assert refused.json()["detail"]["reason"] == reason
    listed = await post(
        stub.client, stub.admin, "live.source.list", {"org": stub.org, "namespace": NS}
    )
    [row] = listed.json()["sources"]
    assert row["pending_spec"] == stub.digest


async def test_a_records_live_binding_is_a_call_its_reader_runs_that_stores_nothing(
    live_catalogue_stub: CatalogueStub,
) -> None:
    """Fails when a read of a record runs its live binding, carries no call to make, or
    when the caller's own call stores a record or a document."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.memory.app import entity_read
    from server.memory.domain.entity_kinds import LiveCall
    from server.operations.base import Role

    stub = live_catalogue_stub
    await stub.approve()
    await stub.run()
    reader = AuthInfo(
        subject="ana", org=stub.org, namespaces=[NS], roles=[Role.VIEWER], is_service_account=False
    )
    held = current_auth_var.set(reader)
    try:
        address = f"entity:{KIND}/abc"
        live = (await entity_read.served_records(stub.org, [address]))[address].live
    finally:
        current_auth_var.reset(held)
    assert live == LiveCall(NAME, "instance", {"id": "abc"})

    def counts() -> list[int]:
        return [
            int(
                stub.ch.command(
                    f"SELECT count() FROM loom.{table} WHERE org = {{org:String}}",
                    parameters={"org": stub.org},
                )
            )
            for table in ("entity_records", "documents")
        ]

    before = counts()
    call = {
        "op": f"{NS}/{live.registration}/{live.operation}",
        "params": dict(live.params),
    }
    answered = await post(
        stub.client, stub.viewer, "live.query", {"org": stub.org, "calls": [call]}
    )
    assert answered.status_code == 200, answered.text[:800]
    [result] = answered.json()["calls"]
    assert result["status"] == "ok", result
    assert result["rows"] == [{"id": "abc", "name": "Instance abc", "region": "east", "tier": "1"}]
    assert counts() == before


async def test_a_full_catalogue_commits_inside_its_state_lease_block(
    monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    """Fails when a commit of PUT_ROWS_MAX records outlasts COMMIT_WORK_S, the part of the
    state lease's block left once put_records has waited for the kind's lease: such a
    commit is cut on every refresh with part of its records written."""
    from server.auth import machines
    from server.core import keyed_hash
    from server.knowledge.app import entity_catalog, item_links_write
    from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
    from server.knowledge.domain.entity_catalog import CatalogueRef
    from server.memory.domain.entity_kinds import PUT_ROWS_MAX, EntitySpec
    from server.memory.domain.provenance import ENTITY_CATALOG_ACTOR, pipeline_actor

    async def opened(*_: Any) -> bool:
        return True

    # The record writers' gates are their own tests'; a test key keeps the deployment's out.
    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    org = unique_org("entity-catalog-full")
    kind = EntitySpec(
        key_pattern="[a-z][a-z0-9-]{1,62}", names=["name"], identity_attributes=["tier"]
    )
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, NS, "entity_type", KIND, "accepted", kind.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )
    ref = CatalogueRef(org, NS, NAME, "d1", CatalogueDeclaration.model_validate(DECLARATION))
    rows = [(f"i-{n:05d}", f"Instance {n}", f"r{n % 100}", "1") for n in range(PUT_ROWS_MAX)]
    async with _in_process.stores():
        projected = await entity_catalog.project(ref, kind, DECLARED, rows)
        started = time.monotonic()
        with pipeline_actor(ENTITY_CATALOG_ACTOR):
            state = await entity_catalog.apply_run(ref, projected)
        elapsed = time.monotonic() - started
    assert (state.state, state.rows, len(state.partitions)) == ("fresh", PUT_ROWS_MAX, 100)
    assert elapsed < entity_catalog.COMMIT_WORK_S, f"the commit took {elapsed:.1f} s"

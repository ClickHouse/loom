"""A decision record rewritten in place under the Postgres authority, on a Postgres
database of its own beside the test ClickHouse: `records.restamp_records` rewrites the key's
held head with its field rows and the record's entry in a pending `record.publish` job
before it writes ClickHouse's row, leaves a record a newer write replaced in the authority
while ClickHouse still holds it active, and makes a record it makes active on a key with no
head that head. A person erasure's clear of their keys takes from a pending publish only
the conflict halves whose side naming the record holds one of the keys, and from the
decision's live head only their people tags, which `pg_memory.tagged_left` counts."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from server.core import ch, jobs, pg
from server.memory.app import pg_delivery, speaker_decisions
from server.memory.app import records as record_app
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import lifecycle, pg_memory, pg_records, record_rewrites, record_schemas
from server.settings import settings
from server.workers import pg_publish_jobs as loop
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "team"
KEY = "deploy:how releases roll out"
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
RECORD = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "reasoning": "A failed release rolls back in seconds.",
    "outcome": "Blue-green",
}
PKEYS = ["pk-ana"]


@pytest.fixture(autouse=True)
def _needs_clickhouse() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as dsn:
        # A pool an earlier test left open still points at its database.
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(loop, "_partitions", {})
        monkeypatch.setattr(loop, "_after", {})
        client = ch.get_client()
        await client.connect()
        try:
            yield dsn
        finally:
            await client.disconnect()
            await pg.close_pool()


async def _clickhouse_record(org: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The key's active decision record at version 2 in ClickHouse with its `outcome` field
    row; both rows."""
    from server.memory.app.kind_records import ensure_kind_schema
    from server.memory.domain.record_kinds import KINDS

    await ensure_kind_schema(org, NS, KINDS[SCHEMA_NAME])
    schema = await record_schemas.by_name(org, NS, SCHEMA_NAME)
    assert schema is not None
    row = {
        "record_id": str(uuid4()),
        "org": org,
        "namespace": NS,
        "schema_id": str(schema["schema_id"]),
        "schema_name": SCHEMA_NAME,
        "memory_key": KEY,
        "memory_id": None,
        "identity_agent": "agent-1",
        "user_id": "-",
        "session_id": "-",
        "record_json": json.dumps(RECORD, sort_keys=True),
        "status": "active",
        "valid_at": NOW,
        "valid_to": None,
        "version": 2,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
    }
    field = {
        "org": org,
        "namespace": NS,
        "schema_name": SCHEMA_NAME,
        "record_id": row["record_id"],
        "field_name": "outcome",
        "field_type": "string",
        "value_string": "Blue-green",
        "value_number": 0.0,
        "value_bool": False,
        "value_state": "value",
        "evidence_id": None,
        "version": 2,
        "created_at": NOW,
        "tombstoned_at": None,
    }
    await ch.get_client().insert("loom.memory_records", [row])
    await ch.get_client().insert("loom.memory_record_fields", [field])
    return row, field


async def _head(row: dict[str, Any], outcome: str) -> None:
    """`row` as the key's head in Postgres, with its `outcome` field row."""
    await pg.execute(
        "INSERT INTO loom.records (org, namespace, schema_name, memory_key, record_id, "
        "schema_id, identity_agent, user_id, session_id, record_json, created_at, updated_at, "
        "version) VALUES ($1, $2, $3, $4, $5::uuid, $6::uuid, 'agent-1', '-', '-', $7, now(), "
        "now(), $8)",
        row["org"],
        NS,
        SCHEMA_NAME,
        KEY,
        row["record_id"],
        row["schema_id"],
        row["record_json"],
        row["version"],
    )
    await pg.execute(
        "INSERT INTO loom.record_fields (org, namespace, record_id, field_name, field_type, "
        "value_string) VALUES ($1, $2, $3::uuid, 'outcome', 'string', $4)",
        row["org"],
        NS,
        row["record_id"],
        json.dumps(outcome),
    )


async def _seeded(org: str) -> dict[str, Any]:
    """The key's active decision record in ClickHouse, its head with an `outcome` field row
    in Postgres, and a pending `record.publish` job carrying it; its row."""
    row, field = await _clickhouse_record(org)
    await _head(row, "Blue-green")
    await jobs.enqueue(
        org, pg_records.KIND, pg_records.encode_payload([row], [field]), namespace=NS
    )
    return row


async def _payload(org: str) -> dict[str, Any]:
    return dict(
        json.loads(await pg.fetchval("SELECT payload::text FROM loom.jobs WHERE org = $1", org))
    )


async def _postgres(org: str, rid: str) -> tuple[Any, ...]:
    """The head's JSON and version, its `outcome` value, and the job's copy of the record."""
    head = await pg.fetchrow(
        "SELECT record_json, version FROM loom.records WHERE org = $1 AND namespace = $2", org, NS
    )
    outcome = await pg.fetchval(
        "SELECT value_string FROM loom.record_fields WHERE org = $1 AND field_name = 'outcome'",
        org,
    )
    (copy,) = (await _payload(org))["memories"][NS]["-"][rid]["records"]
    return (
        json.loads(head["record_json"]),
        int(head["version"]),
        json.loads(outcome),
        json.loads(copy["record_json"]),
    )


async def test_a_rewrite_takes_the_head_and_the_pending_job_before_clickhouse(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rewrite under the Postgres authority leaves the key's head, its field
    rows or a pending job's copy of the record as they were, or writes ClickHouse's row
    before them, so a publication or a restart would serve the old record again."""
    org = unique_org("drecpg")
    row = await _seeded(org)
    rid = row["record_id"]
    seen: list[tuple[Any, ...]] = []
    restamp = record_rewrites.restamp

    async def after_postgres(*args: Any, **kw: Any) -> set[str]:
        seen.append(await _postgres(org, rid))
        return await restamp(*args, **kw)

    monkeypatch.setattr(record_rewrites, "restamp", after_postgres)
    revised = RECORD | {"outcome": "Canary first"}
    change = {rid: record_app.RecordChange(revised, read_version=2)}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, KEY, change) == 1

    stored = await ch.get_client().query_one(
        "SELECT record_json, version FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}",
        {"org": org, "ns": NS, "rid": rid},
    )
    assert stored is not None
    assert json.loads(stored["record_json"]) == revised
    version = int(stored["version"])
    assert version > 2
    assert seen == [(revised, version, "Canary first", revised)]
    assert await _postgres(org, rid) == (revised, version, "Canary first", revised)


async def test_a_rewrite_built_from_a_record_a_newer_write_replaced_is_left(stores: str) -> None:
    """Fails when a rewrite built from ClickHouse's copy of a record the authority already
    superseded takes the head back from the newer record, rewrites the pending job's
    copies, or lands in ClickHouse, so that once the job publishes the key holds two
    active records or the head loses the newer write."""
    org = unique_org("drecpg")
    row, field = await _clickhouse_record(org)
    newer = row | {
        "record_id": str(uuid4()),
        "record_json": json.dumps(RECORD | {"outcome": "Canary first"}, sort_keys=True),
        "version": 5,
    }
    closed = row | {"status": "superseded", "valid_to": NOW, "version": 5}
    await _head(newer, "Canary first")
    fields = [field | {"record_id": newer["record_id"], "value_string": "Canary first"}]
    payload = pg_records.encode_payload([closed, newer], fields)
    await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    pending = await _payload(org)

    change = {row["record_id"]: record_app.RecordChange(RECORD | {"outcome": "Rolling"})}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, KEY, change) == 0
    head = await pg.fetchrow(
        "SELECT record_id::text AS rid, version FROM loom.records WHERE org = $1", org
    )
    assert head is not None and (head["rid"], int(head["version"])) == (newer["record_id"], 5)
    assert await _payload(org) == pending

    records, _fields, _conflicts = pg_records.decode_payload(pending)
    await ch.get_client().insert("loom.memory_records", records)
    active = await ch.get_client().query_all(
        "SELECT toString(record_id) AS rid FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND status = 'active'"
        " AND tombstoned_at IS NULL",
        {"org": org, "ns": NS},
    )
    assert [str(r["rid"]) for r in active] == [newer["record_id"]]


async def test_a_record_made_active_on_a_key_with_no_head_becomes_its_head(stores: str) -> None:
    """Fails when a rewrite that makes a closed record active on a key with no head writes
    none: ClickHouse would hold an active record the authority does not."""
    org = unique_org("drecpg")
    row, _field = await _clickhouse_record(org)
    rid = row["record_id"]
    closed = row | {"status": "superseded", "valid_to": NOW, "version": 3}
    await ch.get_client().insert("loom.memory_records", [closed])
    change = {rid: record_app.RecordChange(RECORD, status="active", valid_to=None)}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, KEY, change) == 1

    stored = await ch.get_client().query_one(
        "SELECT status, version FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND record_id = {rid:UUID}",
        {"org": org, "ns": NS, "rid": rid},
    )
    assert stored is not None and stored["status"] == "active"
    head = await pg.fetchrow(
        "SELECT record_id::text AS rid, version FROM loom.records WHERE org = $1", org
    )
    assert head is not None and (head["rid"], int(head["version"])) == (rid, stored["version"])
    outcome = await pg.fetchval(
        "SELECT value_string FROM loom.record_fields WHERE org = $1 AND field_name = 'outcome'",
        org,
    )
    assert json.loads(outcome) == "Blue-green"


def _ref_value(name: str, key: str) -> str:
    """An owner or decision maker value as a record write stores it in a conflict row: the
    JSON of the ref's JSON text."""
    return json.dumps(json.dumps({"group": "", "keys": [key], "name": name}))


def _conflict(
    org: str, incoming: str, prior: str, field: str, values: tuple[str, str], source_class: str
) -> dict[str, Any]:
    """A conflict row of `field` between the records `incoming` and `prior`, holding the
    incoming and the prior value of `values`."""
    return {
        "org": org,
        "namespace": NS,
        "schema_name": SCHEMA_NAME,
        "memory_key": KEY,
        "field_name": field,
        "incoming_value": values[0],
        "prior_value": values[1],
        "incoming_record_id": incoming,
        "prior_record_id": prior,
        "incoming_memory_id": None,
        "prior_memory_id": None,
        "detected_at": NOW,
        "resolved_at": None,
        "version": 2,
        "tombstoned_at": None,
        "source_class": source_class,
    }


async def test_a_key_clear_takes_from_a_pending_publish_only_the_conflicts_holding_the_keys(
    stores: str,
) -> None:
    """Fails when the erasure form's clear of a person's keys leaves in a pending
    `record.publish` entry a conflict half whose side naming the record holds one of the
    keys, drops another conflict or another record's entry, or leaves a class beside the
    wrong conflict: a resend would insert the person's keys again, lose a conflict
    between two other people, or insert a conflict under another one's class."""
    org = unique_org("drecpg")
    row, field = await _clickhouse_record(org)
    await _head(row, "Blue-green")
    rid = row["record_id"]
    other = row | {"record_id": str(uuid4()), "status": "superseded", "valid_to": NOW}
    oid = other["record_id"]
    ana, ben = _ref_value("Ana Ruiz", PKEYS[0]), _ref_value("Ben Ode", "pk-ben")
    conflicts = [
        # The record's owner holds the person's key: this half goes.
        _conflict(org, rid, oid, "owner_ref", (ana, ben), "asserted"),
        # Only the other record's side holds it: the conflict stays.
        _conflict(org, rid, oid, "decision_maker_ref", (ben, ana), "derived"),
        _conflict(org, rid, oid, "outcome", ('"Canary first"', '"Blue-green"'), "imported"),
        # The record is the prior side, and its owner holds the key: this half goes.
        _conflict(org, oid, rid, "owner_ref", (ben, ana), "external"),
    ]
    payload = pg_records.encode_payload([row, other], [field], conflicts)
    await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    entries = (await _payload(org))["memories"][NS]["-"]
    assert len(entries[rid]["conflicts"]) == 3 and len(entries[rid]["priors"]) == 1

    change = {rid: record_app.RecordChange(RECORD, read_version=2)}
    rewritten = await record_app.restamp_records(
        org, NS, SCHEMA_NAME, KEY, change, scrub=True, conflict_keys=PKEYS
    )
    assert rewritten == 1

    pending = await _payload(org)
    entry = pending["memories"][NS]["-"][rid]
    assert [c["field_name"] for c in entry["conflicts"]] == ["decision_maker_ref", "outcome"]
    assert entry["conflict_classes"] == ["derived", "imported"]
    assert entry["priors"] == []
    assert pending["memories"][NS]["-"][oid] == entries[oid]
    _records, _fields, sent = pg_records.decode_payload(pending)
    assert sorted((c["field_name"], c["source_class"]) for c in sent) == [
        ("decision_maker_ref", "derived"),
        ("outcome", "imported"),
    ]


async def test_the_tag_clear_takes_the_persons_people_tags_from_the_live_head(
    stores: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `pg_memory.tagged_left` misses the live head holding the person's people
    tags or counts it once `speaker_decisions.clear_people` ran, or when the clear takes
    another person's tags: the census would pass while the people read still finds the
    decision by the person's keys, or the erasure would remove someone else."""
    from tests.integration import _lineage as lineage

    monkeypatch.setattr(settings, "llm_provider", "fake")
    # A revision with no vectors staged is published at once, so a lane pass sends it.
    monkeypatch.setattr(pg_memory, "STAGE_MISS_AFTER_S", 0.0)
    org = unique_org("drecpg")
    citation = f"knowledge:{NS}/design/releases.md"
    key = await lineage.record_as_extractor(org, NS, citation, RECORD["scenario"], "Blue-green")
    memory_id = await pg.fetchval(
        "SELECT memory_id::text FROM loom.memory_current WHERE org = $1 AND memory_key = $2",
        org,
        key,
    )
    ana, ben = key_tags(PKEYS), key_tags(["pk-ben"])
    written = await lifecycle.write_versions_by_ids(
        org, [memory_id], lambda _r: {"tags": [*ana, *ben]}, namespace=NS
    )
    assert written
    # The clear finds the tagged row in ClickHouse's copy, which a lane pass publishes.
    sent = await pg_delivery.lane_pass()
    assert sent.claimed and sent.published == sent.claimed
    assert await pg_memory.tagged_left(org, NS, [key], ana) == 1

    decision = (NS, EXTRACTOR_AGENT, "-", "-", key)
    assert await speaker_decisions.clear_people(org, decision, PKEYS) == 1
    assert await pg_memory.tagged_left(org, NS, [key], ana) == 0
    assert await pg_memory.tagged_left(org, NS, [key], ben) == 1

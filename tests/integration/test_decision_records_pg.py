"""A decision record rewritten in place under the Postgres authority, on a Postgres
database of its own beside the test ClickHouse: `records.restamp_records` rewrites the key's
held head with its field rows and the record's entry in a pending `record.publish` job
before it writes ClickHouse's row."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from server.core import ch, jobs, pg
from server.memory.app import records as record_app
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.store import pg_records, record_rewrites, record_schemas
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


async def _seeded(org: str) -> dict[str, Any]:
    """The key's active decision record in ClickHouse, its head with an `outcome` field row
    in Postgres, and a pending `record.publish` job carrying it; its row."""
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
    await pg.execute(
        "INSERT INTO loom.records (org, namespace, schema_name, memory_key, record_id, "
        "schema_id, identity_agent, user_id, session_id, record_json, created_at, updated_at, "
        "version) VALUES ($1, $2, $3, $4, $5::uuid, $6::uuid, 'agent-1', '-', '-', $7, now(), "
        "now(), 2)",
        org,
        NS,
        SCHEMA_NAME,
        KEY,
        row["record_id"],
        row["schema_id"],
        row["record_json"],
    )
    await pg.execute(
        "INSERT INTO loom.record_fields (org, namespace, record_id, field_name, field_type, "
        "value_string) VALUES ($1, $2, $3::uuid, 'outcome', 'string', $4)",
        org,
        NS,
        row["record_id"],
        json.dumps("Blue-green"),
    )
    payload = pg_records.encode_payload([row], [field])
    await jobs.enqueue(org, pg_records.KIND, payload, namespace=NS)
    return row


async def _postgres(org: str, rid: str) -> tuple[Any, ...]:
    """The head's JSON and version, its `outcome` value, and the job's copy of the record."""
    head = await pg.fetchrow(
        "SELECT record_json, version FROM loom.records WHERE org = $1 AND namespace = $2", org, NS
    )
    outcome = await pg.fetchval(
        "SELECT value_string FROM loom.record_fields WHERE org = $1 AND field_name = 'outcome'",
        org,
    )
    payload = json.loads(
        await pg.fetchval("SELECT payload::text FROM loom.jobs WHERE org = $1", org)
    )
    (copy,) = payload["memories"][NS]["-"][rid]["records"]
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

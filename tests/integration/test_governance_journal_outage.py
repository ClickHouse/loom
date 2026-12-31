"""A governance journal store outage, with the outbox under the Postgres authority in a
database of the test's own (LOOM_PG_DSN) and the journal on a bucket of its own created with
object lock on an S3-compatible store (LOOM_TEST_S3_ENDPOINT); skipped without either. The
drainer's passes run in this process, as a workers process runs them, signing with
in-memory audit keys; the bucket is unreachable while the store's endpoint names a port no
one listens on:

- a memory removal commits with its outbox row while the bucket is unreachable; each pass
  appends nothing, names the store, and reports the undrained rows and the oldest one's
  age, and the readiness check fails with a reason that starts
  `governance_journal_unavailable`;
- a process that starts afresh with the bucket back (the drainer's state gone, as after a
  restart) journals each row exactly once, and the chain verifies;
- an outage past the outbox's keep period drops no undrained day: rows committed nine days
  ago stay in the outbox while the bucket is unreachable, and their day leaves once the
  journal holds each of them."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import machines
from server.core import cell, governance_journal, object_store, pg
from server.core import governance_journal_store as journal_store
from server.core.governance_journal_store import CONTROL_KINDS, verify_range
from server.core.logging_config import request_id_var
from server.core.store import governance_outbox as outbox
from server.memory.store import pg_memory, rows
from server.settings import settings
from server.workers import governance_journal_drainer as drainer
from server.workers import governance_journal_health as health
from server.workers import pass_context
from tests.fixtures.governance import journal_env, outbox_row
from tests.integration._pg_database import own_database
from tests.integration._ports import free_port
from tests.integration._review_rule import rules_off

pytestmark = pytest.mark.asyncio


@dataclass
class Outage:
    db: Any  # an admin connection to the test's database
    endpoint: str  # the S3-compatible store's
    counts: dict[str, int] = field(default_factory=dict)  # the last pass's public counts

    def down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The bucket unreachable: its endpoint names a port no one listens on."""
        monkeypatch.setattr(settings, "document_s3_endpoint_url", f"http://127.0.0.1:{free_port()}")
        object_store._client_for.cache_clear()

    def up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "document_s3_endpoint_url", self.endpoint)
        object_store._client_for.cache_clear()

    async def run(self) -> dict[str, int]:
        self.counts.clear()
        await drainer.run_pass()
        return dict(self.counts)


def _restart() -> None:
    """A workers process that starts afresh: no drain state, no store opened yet."""
    drainer._reset_for_tests()
    journal_store._reset_for_tests()
    health._reset_for_tests()


@pytest.fixture
async def outage(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Outage]:
    endpoint = os.environ.get("LOOM_TEST_S3_ENDPOINT") or pytest.skip("needs LOOM_TEST_S3_ENDPOINT")
    import boto3

    for name, value in {
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_DEFAULT_REGION": "us-east-1",
    }.items():
        monkeypatch.setenv(name, value)
    bucket = f"loom-it-outage-{uuid.uuid4().hex[:12]}"
    import asyncpg

    async with own_database(steps_passed=True) as dsn:
        await pg.close_pool()
        boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1").create_bucket(
            Bucket=bucket, ObjectLockEnabledForBucket=True
        )
        for name, value in {
            "storage_authority": "postgres",
            "pg_dsn": dsn,
            "cell": "",
            "document_object_store": "s3",
            "document_s3_bucket": bucket,
            "document_s3_endpoint_url": endpoint,
            "document_s3_region": "us-east-1",
            "document_s3_prefix": "it/originals",
            "document_s3_connect_timeout_s": 1.0,
            "governance_journal_store": "",
            "governance_journal_failure_domain": "zone-b",
            "governance_journal_object_lock_days": 1,
        }.items():
            monkeypatch.setattr(settings, name, value)
        monkeypatch.setattr(pg, "_expected", None)
        object_store._client_for.cache_clear()
        journal_env(monkeypatch)
        monkeypatch.setattr(cell, "_deployment_id", f"acme-{uuid.uuid4().hex[:8]}")

        async def fleet_at(_ch: Any, _migration: int) -> bool:
            return True

        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        assert governance_journal.outbox_store() == "postgres"
        conn = await asyncpg.connect(dsn)
        found = Outage(conn, endpoint)
        monkeypatch.setattr(pass_context, "public_counts", lambda **c: found.counts.update(c))
        _restart()
        try:
            yield found
        finally:
            await conn.close()
            await pg.close_pool()
            object_store._client_for.cache_clear()
            _restart()


@contextmanager
def _request() -> Iterator[str]:
    """A request id, which the removal's record carries as its change id."""
    rid = uuid.uuid4().hex
    token = request_id_var.set(rid)
    try:
        yield rid
    finally:
        request_id_var.reset(token)


async def _remove_a_memory(key: str) -> str:
    """A memory written, then removed as `memory.delete` removes it under the Postgres
    authority: its tombstone and its outbox row in one transaction. Its record id."""
    value = f"the deploy window of {key} is friday"
    first = rows.build_first_version_row(
        {
            "org": "acme",
            "namespace": "team",
            "agent": "a",
            "user_id": "u1",
            "session_id": "s1",
            "memory_key": key,
            "memory_type": "semantic",
            "value": value,
            "confidence": 0.9,
            "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "actor": "user:a",
            "source_class": "user",
            "version": rows.next_version(),
        },
        now=datetime.now(UTC),
    )
    (stored,) = (
        await pg_memory.commit_versions(
            [first], [{}], writer="human:test", rules=rules_off([first]), protection=frozenset()
        )
    ).rows
    head = rows._hydrate(stored)
    tombstone = rows.build_memory_version_row(
        head, tombstoned_at=datetime.now(UTC), version=rows.version_over(head), expires_at=None
    )
    with _request():
        async with governance_journal.removal(
            "memory.delete",
            org="acme",
            namespace="team",
            body={"ids": [str(head.memory_id)]},
            actor="user:a",
            agent="a",
            user_id="u1",
            session_id="s1",
            at_store_write=True,
        ) as (record_id,):
            await pg_memory.commit_versions(
                [tombstone],
                [{}],
                writer="human:test",
                rules=rules_off([tombstone]),
                protection=frozenset(),
            )
    return str(record_id)


async def _outbox_ids(db: Any) -> set[str]:
    return {
        str(r["record_id"]) for r in await db.fetch("SELECT record_id FROM loom.governance_outbox")
    }


async def _journalled() -> list[str]:
    st = journal_store.open_store(read_only=True)
    assert st is not None
    return [r.record_id async for r in st.read() if r.kind not in CONTROL_KINDS]


async def test_an_outage_serves_removals_and_journals_each_once_when_the_store_returns(
    outage: Outage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removal needs the journal store to commit, when a pass during the
    outage appends, reports nothing or keeps readiness passing, or when the rows that waited
    are journalled twice or not at all after a restart."""
    outage.down(monkeypatch)
    first = await outage.run()
    assert (first["configured"], first["undrained"]) == (1, 0)
    removed = [await _remove_a_memory(f"k{i}") for i in range(3)]
    assert set(removed) <= await _outbox_ids(outage.db)
    await asyncio.sleep(1.1)
    second = await outage.run()
    assert second["undrained"] == 3 and second["oldest_undrained_seconds"] >= 1, second
    assert "appended" not in second
    assert drainer.state().store_error == "bucket unreachable (EndpointConnectionError)"
    check = await health.readiness_check()
    assert not check.ok
    assert check.reason == (
        "governance_journal_unavailable: bucket unreachable (EndpointConnectionError)"
    )

    _restart()
    outage.up(monkeypatch)
    back = await outage.run()
    journalled = await _journalled()
    assert all(journalled.count(rid) == 1 for rid in removed), journalled
    assert len(journalled) == len(removed)
    # Everything the journal holds was appended now: the genesis, the coverage records and
    # the rows that waited.
    assert back["appended"] == back["head_seq"]
    assert back["undrained"] == 0
    assert (await outage.run())["appended"] == 0
    st = journal_store.open_store(read_only=True)
    assert st is not None and (await verify_range(st)).ok


async def test_an_outage_past_the_keep_period_drops_no_undrained_day(
    outage: Outage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an outbox day past its keep period leaves before the journal holds each of
    its rows: a restore after it could not take those removals out again."""
    old = [outbox_row(datetime.now(UTC)) for _ in range(2)]
    await outbox.insert_pg(old, conn=None)
    await outage.db.execute(
        "UPDATE loom.governance_outbox SET committed_at = now() - interval '9 days' "
        "WHERE record_id = ANY($1::uuid[])",
        [r["record_id"] for r in old],
    )
    fresh = outbox_row(datetime.now(UTC))
    await outbox.insert_pg([fresh], conn=None)
    ids = {r["record_id"] for r in old}

    outage.down(monkeypatch)
    for _ in range(2):
        assert "dropped_days" not in await outage.run()
    assert ids <= await _outbox_ids(outage.db)

    _restart()
    outage.up(monkeypatch)
    back = await outage.run()
    assert back["dropped_days"] == 1, back
    left = await _outbox_ids(outage.db)
    assert not ids & left and fresh["record_id"] in left
    journalled = await _journalled()
    assert all(journalled.count(rid) == 1 for rid in ids | {fresh["record_id"]}), journalled

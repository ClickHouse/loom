"""The publication lanes against Postgres, on a database of the test's own (LOOM_PG_DSN), and
this process's ClickHouse client: a lane pass publishes what a writer left, with the
vectors it staged, and raises the write stamp the evidence rule reads; the delivery's
completion drops its staged vectors and the retention sweep the ones no delivery owes; the
statements that hand back a send with no answer (fenced, isolated, counted) or a claim held
back unsent, and a claim that leaves out the deliveries sent alone; parked deliveries are
released with their attempts at 0; and two processes share the lane slots
(server/memory/app/pg_lanes.py)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from typing import Any

import numpy as np
import pytest

from bench import scale_drain as drain
from server.core import leases, pg, write_stamps
from server.memory.app import pg_delivery, pg_lanes
from server.memory.store import pg_memory
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """A Postgres database of the test's own, and the ClickHouse client connected."""
    from server.core.ch import get_client

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        ch = get_client()
        await ch.connect()
        try:
            yield
        finally:
            await pg.close_pool()
            await ch.disconnect()


async def _stage(count: int) -> list[dict[str, Any]]:
    """`count` revisions of one namespace of a fresh org, committed with no publisher."""
    org = unique_org("lanes")
    return await drain.stage([(org, "ns0")] * count, 1)


def _bfloat16(values: list[float]) -> bytes:
    return (np.array(values, dtype="<f4").view("<u4") >> 16).astype("<u2").tobytes()


async def _stage_vectors(row: dict[str, Any], version: int, vector: list[float]) -> None:
    from server.embedding import get_embedder

    await pg.execute(
        "INSERT INTO loom.memory_vector_stage (org, namespace, agent, user_id, session_id, "
        "memory_id, version, content_sha256, embedding_model, embedding, key_embedding) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)",
        row["org"],
        row["namespace"],
        row["agent"],
        row["user_id"],
        row["session_id"],
        row["memory_id"],
        version,
        row["content_sha256"],
        get_embedder().model_name,
        _bfloat16(vector),
        _bfloat16(vector),
    )


async def _staged_versions(org: str) -> list[int]:
    rows = await pg.fetch(
        "SELECT version FROM loom.memory_vector_stage WHERE org = $1 ORDER BY version", org
    )
    return [int(r["version"]) for r in rows]


async def test_a_lane_pass_publishes_what_a_writer_left_with_the_vectors_it_staged(
    stores: None, monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    from server.embedding import get_embedder

    committed = await _stage(3)
    first, org = committed[0], committed[0]["org"]
    vector = [0.5] + [0.0] * (get_embedder().dim - 1)
    version = int(first["version"])
    await _stage_vectors(first, version, vector)
    await _stage_vectors(first, version + 1000, vector)  # a version no delivery owes
    seen: list[Any] = []
    documents = pg_delivery._search_documents

    async def recorded(claims: list[Any], **kw: Any) -> list[dict[str, Any]]:
        seen.extend(claims)
        return await documents(claims, **kw)

    monkeypatch.setattr(pg_delivery, "_search_documents", recorded)
    done = await pg_delivery.lane_pass()
    assert (done.claimed, done.published, done.failed, done.unanswered) == (3, 3, 0, 0)
    (mine,) = [c for c in seen if str(c.row["memory_id"]) == str(first["memory_id"])]
    assert mine.staged == pg_memory.Staged(get_embedder().model_name, vector, vector)
    assert [c.staged for c in seen if c is not mine] == [None, None]
    versions = {(r["org"], r["namespace"], r["memory_key"]): int(r["version"]) for r in committed}
    assert drain.verify(ch_client, org, versions) == {
        "missing": {"memory": 0, "memory_embeddings": 0}
    }
    age = await write_stamps.newest_age()
    assert age is not None and 0 <= age < 60  # the evidence a silent send is judged by
    # The completion took the delivered version's staged vectors; the sweep takes the
    # rest once no delivery owes them.
    assert await _staged_versions(org) == [version + 1000]
    monkeypatch.setattr(pg_memory, "STAGE_GRACE_S", 0.0)
    owed = (await _stage(1))[0]
    await _stage_vectors(owed, int(owed["version"]), vector)
    deleted, _ = await pg_memory.sweep_staged(100)
    assert deleted == 1 and await _staged_versions(org) == []
    assert await _staged_versions(owed["org"]) == [int(owed["version"])]  # still owed


async def _claim(org: str) -> pg_memory.Claimed:
    (claim,) = await pg_memory.claim_due(10, refused=[], scope=(org, "ns0"))
    return claim


async def _delivery(org: str) -> dict[str, Any]:
    row = await pg.fetchrow(
        "SELECT held, attempts, isolate, last_error, fenced_until, "
        "extract(epoch FROM lease_until - now()) AS due_in "
        "FROM loom.memory_deliveries WHERE org = $1",
        org,
    )
    return dict(row)


async def test_an_unanswered_send_is_handed_back_fenced_and_a_held_back_claim_unfenced(
    stores: None,
) -> None:
    org = (await _stage(1))[0]["org"]
    claim = await _claim(org)
    assert not claim.suspect and not claim.isolate
    (held,) = await pg_memory.renew([claim])
    await pg_memory.release_unanswered([held], isolate=[True], counted=[True])
    after = await _delivery(org)
    assert not after["held"] and after["attempts"] == 1 and after["isolate"]
    assert after["fenced_until"] is not None and after["last_error"] == pg_memory.UNANSWERED_ALONE
    assert 0 < after["due_in"] <= 0.2
    await asyncio.sleep(0.3)
    # Isolated now: a claim that takes none to send alone leaves it.
    assert await pg_memory.claim_due(10, refused=[], scope=(org, "ns0"), alone=False) == []
    again = await _claim(org)
    assert again.suspect and again.isolate and again.attempts == 1
    # Held back unsent: due in 0.2 s, nothing counted, no fence moved.
    await pg_memory.hold_back([again])
    unsent = await _delivery(org)
    assert unsent["attempts"] == 1 and unsent["fenced_until"] == after["fenced_until"]
    assert 0 < unsent["due_in"] <= 0.2


async def test_a_parked_delivery_is_released_with_its_attempts_at_0(stores: None) -> None:
    org = (await _stage(1))[0]["org"]
    claim = await _claim(org)
    assert await pg_memory.record_failure([claim], RuntimeError("refused"), park=True) == 1
    assert await pg_memory.parked_to_release(org) == 1
    assert await pg_memory.parked_to_release(org, "another") == 0
    assert await pg_memory.release_parked(org) == 1
    released = await _delivery(org)
    assert released["attempts"] == 0 and released["last_error"] == ""
    assert released["due_in"] <= 0
    assert (await _claim(org)).attempts == 0


async def test_two_processes_share_the_lane_slots(
    stores: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lane_pass(*, outage: bool = False) -> pg_delivery.LanePass:
        return pg_delivery.LanePass()

    monkeypatch.setattr(pg_delivery, "lane_pass", lane_pass)
    monkeypatch.setattr(settings, "pg_publish_lanes", 2)
    a, b = pg_lanes.Lanes(f"a-{time.monotonic_ns()}"), pg_lanes.Lanes(f"b-{time.monotonic_ns()}")
    try:
        await a.balance()
        await b.balance()
        assert len(a.slots) == 2 and b.slots == {}
        assert await leases.live_rows(pg_lanes.PRESENCE) == 2
        await a.balance()
        await b.balance()
        assert len(a.slots) == len(b.slots) == 1
        assert set(a.slots) | set(b.slots) == {0, 1}
    finally:
        await a.stop(timeout_s=2)
        await b.stop(timeout_s=2)
    assert await leases.live_rows(pg_lanes.PRESENCE) == 0
    assert await leases.live_rows(pg_lanes.SLOT) == 0
